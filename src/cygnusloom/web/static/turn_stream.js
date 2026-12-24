(() => {
  const transcript = document.querySelector("[data-transcript]");

  // The transcript follows new content only while the reader is at the bottom. Scrolling up
  // leaves their place alone and reveals the jump button; sending a message pins the bottom
  // again, since the new message and its reply are what the reader is waiting to see.
  const jumpButton = document.querySelector("[data-jump-to-bottom]");
  const NEAR_BOTTOM_PX = 32;
  let followBottom = true;
  const atBottom = () =>
    !transcript ||
    transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight <= NEAR_BOTTOM_PX;
  const scrollToBottom = () => {
    if (transcript) transcript.scrollTop = transcript.scrollHeight;
  };
  const updateJump = () => {
    if (jumpButton) jumpButton.hidden = atBottom();
  };
  // Keep the reader at the bottom, unless they scrolled up to read something earlier.
  const scrollDown = () => {
    if (followBottom) scrollToBottom();
    updateJump();
  };
  const syncFollow = () => {
    followBottom = atBottom();
    updateJump();
  };
  // Opening a campaign shows its newest message. The first scroll can come before the layout
  // is final: a phone's browser chrome changes the viewport after the page renders, the window
  // may be resized, an image can load, or a back-forward cache restore brings its own scroll
  // position back. Pin the bottom again on those changes, and show the jump button as soon as
  // the transcript is no longer at the bottom.
  const pinBottom = () => {
    followBottom = true;
    scrollToBottom();
    updateJump();
  };
  const keepBottom = () => {
    if (followBottom) scrollToBottom();
    updateJump();
  };
  pinBottom();
  transcript?.addEventListener("scroll", syncFollow, { passive: true });
  window.addEventListener("resize", keepBottom);
  window.visualViewport?.addEventListener("resize", keepBottom);
  window.addEventListener("pageshow", (event) => {
    pinBottom();
    // A restored page can put its old scroll position back after the event.
    if (event.persisted) requestAnimationFrame(pinBottom);
  });
  // An image in a reply grows the transcript after it loads, without resizing its box.
  transcript?.addEventListener("load", keepBottom, true);
  // A transcript in a hidden view has no size yet; showing the Play view resizes it, and this
  // observer then brings it to the bottom for a reader who has not scrolled away.
  const transcriptResize =
    transcript && "ResizeObserver" in window ? new ResizeObserver(keepBottom) : null;
  transcriptResize?.observe(transcript);
  jumpButton?.addEventListener("click", pinBottom);

  const composer = document.getElementById("composer");
  if (!composer || !composer.dataset.streamAction || !window.ReadableStream) return;

  const errorBox = document.querySelector(".turn-error");
  const textarea = composer.querySelector("textarea");
  const submit = composer.querySelector('button[type="submit"]');
  const liveUrl = document.querySelector("[data-live-url]")?.dataset.liveUrl;
  const NOT_SAVED = "The reply was not saved. Your message is still in the box.";
  const FLASH_KEY = "cygnus-turn-error";
  const FOCUS_KEY = "cygnus-focus-composer";
  // True while this page is streaming its own turn, so the background live check leaves it alone.
  let localTurn = false;

  class TurnFailure extends Error {}

  // A reply streams as plain deltas but is shown as the markdown the server saves. Paints are
  // batched to one per frame: a fast model sends many deltas, and rendering each one would
  // reflow the transcript just as often. The fallback still escapes the text it shows.
  const renderMarkdown = (text) =>
    window.renderMarkdown
      ? window.renderMarkdown(text)
      : String(text)
          .replace(/[&<>"']/g, (ch) => `&#${ch.charCodeAt(0)};`)
          .replace(/\n/g, "<br>");
  const paint = (target) => {
    if (target.frame) return;
    target.frame = requestAnimationFrame(() => {
      target.frame = 0;
      if (target.content.dataset.raw === target.text) return;
      target.content.dataset.raw = target.text;
      target.content.innerHTML = renderMarkdown(target.text);
      scrollDown();
    });
  };

  const addBubble = (role, label) => {
    for (const placeholder of transcript.querySelectorAll(":scope > p.muted")) {
      placeholder.remove();
    }
    const bubble = document.createElement("div");
    bubble.className = `message ${role}`;
    const header = document.createElement("div");
    header.className = "message-header";
    const name = document.createElement("span");
    name.className = "role";
    name.textContent = label;
    header.append(name);
    const content = document.createElement("div");
    content.className = "content";
    bubble.append(header, content);
    let status = null;
    let statusText = null;
    if (role === "assistant") {
      bubble.classList.add("streaming");
      status = document.createElement("div");
      status.className = "turn-status";
      status.setAttribute("role", "status");
      const spinner = document.createElement("span");
      spinner.className = "spinner";
      spinner.setAttribute("aria-hidden", "true");
      statusText = document.createElement("span");
      status.append(spinner, statusText);
      bubble.append(status);
    }
    transcript.append(bubble);
    scrollDown();
    return { bubble, content, status, statusText, text: "", frame: 0 };
  };

  // Log entries sit in the chat just before the reply they belong to.
  const appendLog = (text, hidden, before) => {
    const line = document.createElement("div");
    line.className = hidden ? "log-line hidden-event" : "log-line";
    line.textContent = text;
    transcript.insertBefore(line, before);
  };

  // "busy" while the GM is working on a turn; "waiting" once the page is ready for player input.
  const setGmState = (state) => {
    transcript.dataset.gmState = state;
  };

  const setBusy = (busy) => {
    submit.disabled = busy;
    textarea.readOnly = busy;
    setGmState(busy ? "busy" : "waiting");
  };

  const showError = (message) => {
    errorBox.textContent = message;
    errorBox.hidden = false;
  };

  // "X is typing" hints. A hint is sent at most every couple of seconds while the box holds
  // text, and expires on the server when the player stops. Other players' hints arrive in the
  // live snapshots, so this page never polls for them.
  const typingNote = document.querySelector("[data-typing-note]");
  const viewerId = Number(composer.dataset.viewerId || 0);
  const TYPING_EVERY_MS = 2000;
  let typingSentAt = 0;
  let typingShown = false;
  const sendTyping = (active) => {
    const url = composer.dataset.typingUrl;
    if (!url) return;
    const token = composer.querySelector('input[name="csrf_token"]');
    const data = new FormData();
    data.set("csrf_token", token ? token.value : "");
    data.set("active", active ? "1" : "0");
    data.set("name", composer.dataset.playerName || "");
    fetch(url, { method: "POST", body: data, credentials: "same-origin", keepalive: true }).catch(
      () => {
        // A missed hint is harmless; the next keystroke sends another one.
      },
    );
  };
  const stopTyping = () => {
    typingSentAt = 0;
    if (!typingShown) return;
    typingShown = false;
    sendTyping(false);
  };
  const noteTyping = () => {
    if (textarea.disabled || textarea.readOnly) return;
    if (!textarea.value.trim()) {
      stopTyping();
      return;
    }
    const now = Date.now();
    if (typingShown && now - typingSentAt < TYPING_EVERY_MS) return;
    typingSentAt = now;
    typingShown = true;
    sendTyping(true);
  };
  const applyTyping = (typers) => {
    if (!typingNote) return;
    const selfId = Number(composer.dataset.viewerId || viewerId);
    const names = (Array.isArray(typers) ? typers : [])
      .filter((typer) => Number(typer?.id) !== selfId && typer?.name)
      .map((typer) => String(typer.name));
    if (!names.length) {
      typingNote.hidden = true;
      typingNote.textContent = "";
      return;
    }
    const text =
      names.length === 1
        ? `${names[0]} is typing…`
        : names.length === 2
          ? `${names[0]} and ${names[1]} are typing…`
          : `${names.slice(0, -1).join(", ")}, and ${names[names.length - 1]} are typing…`;
    typingNote.textContent = text;
    typingNote.hidden = false;
  };
  textarea.addEventListener("input", noteTyping);
  window.addEventListener("pagehide", stopTyping);

  const readLines = async (body, onLine) => {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let pending = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      pending += decoder.decode(value, { stream: true });
      let newline = pending.indexOf("\n");
      while (newline !== -1) {
        const line = pending.slice(0, newline).trim();
        pending = pending.slice(newline + 1);
        if (line) onLine(JSON.parse(line));
        newline = pending.indexOf("\n");
      }
    }
    pending += decoder.decode();
    if (pending.trim()) onLine(JSON.parse(pending.trim()));
  };

  // Streams one turn into `reply`. Resolves once the server has saved the reply or paused for
  // the player; the page then reloads so it shows the server's state. `attempt.started` is set
  // once the server accepts the message, after which a failure must reload rather than restore
  // the draft, because the message is already saved.
  const playTurn = async (url, data, reply, attempt) => {
    const response = await fetch(url, {
      method: "POST",
      body: data,
      credentials: "same-origin",
      headers: { Accept: "application/x-ndjson" },
    });
    const isStream = (response.headers.get("content-type") || "").includes("ndjson");
    if (!response.ok || !isStream) {
      throw new TurnFailure("Could not send your message. Reload the page and try again.");
    }
    attempt.started = true;
    let finished = false;
    // The bubble the reply streams into. An out-of-character reply can be followed by the story.
    let current = reply;
    await readLines(response.body, (item) => {
      switch (item.type) {
        case "status":
          current.statusText.textContent = item.text;
          current.status.hidden = false;
          scrollDown();
          break;
        case "log":
          appendLog(item.text, item.hidden, current.bubble);
          refreshMap();
          scrollDown();
          break;
        case "delta":
          current.status.hidden = true;
          current.text += item.text;
          paint(current);
          break;
        case "retract":
          // A retracted narration is written again in the same message, so clear both the
          // raw text and any paint still waiting for the next frame.
          if (current.frame) {
            cancelAnimationFrame(current.frame);
            current.frame = 0;
          }
          current.text = "";
          delete current.content.dataset.raw;
          current.content.textContent = "";
          current.status.hidden = false;
          scrollDown();
          break;
        case "next_message":
          current = addBubble("assistant", "Cygnus");
          break;
        case "saved":
        case "prompt":
          finished = true;
          break;
        case "error":
          throw new TurnFailure(item.message);
        default:
          break;
      }
    });
    if (!finished) throw new Error("connection ended early");
  };

  const reload = () => {
    // Keep the hash, such as #view-settings, so the reader stays on the view they were using.
    window.location.assign(window.location.href);
  };

  const rememberFocus = () => sessionStorage.setItem(FOCUS_KEY, "1");

  // The last server-rendered markup for each live region. The DOM itself is not a reliable
  // comparison: scripts change tab state, filters, and map zoom, so a view can differ from the
  // server's markup even when the campaign has not changed. Comparing with the last markup we
  // applied tells us whether the server has anything new to show.
  const liveMarkup = {
    transcript: null,
    scene: document.querySelector(".scene-bar")?.outerHTML ?? null,
    side: null,
    tools: null,
  };
  const liveViewMarkup = new Map();
  const liveOverlayMarkup = new Map();

  // Replace the views with the server's current state instead of navigating. The composer and
  // transcript elements stay in place, so their handlers and the streaming helpers keep working
  // and the player keeps their scroll position and focus. Each region is rebuilt only when the
  // server markup changed: most live events (a music cue, a quiet token move, a clock tick) leave
  // the page as it was, and replacing every view anyway churned a large campaign's DOM on every
  // event.
  const applyLive = (html) => {
    const template = document.createElement("template");
    template.innerHTML = html.trim();
    const freshPlay = template.content.querySelector('[data-view="play"]');
    const currentPlay = document.querySelector('[data-view="play"]');
    const freshTranscript = freshPlay?.querySelector("[data-transcript]");
    if (!freshPlay || !currentPlay || !freshTranscript) return false;

    const selectedTabs = Array.from(
      document.querySelectorAll('[role="tab"][aria-selected="true"]'),
      (tab) => tab.id,
    ).filter(
      // Character and Inventory sub-tabs follow the server's character default instead.
      (id) => !document.getElementById(id)?.closest("[data-character-tabs]"),
    );
    const characterTabs = Array.from(
      document.querySelectorAll("[data-character-tabs]"),
      (list) => ({
        key: list.dataset.characterTabs,
        defaultCharacter: list.dataset.defaultCharacter || "",
        chosenCharacter: list.dataset.chosenCharacter || "",
      }),
    );
    const scrolls = new Map();
    for (const element of document.querySelectorAll(".views [id]")) {
      if (element.scrollTop) scrolls.set(element.id, element.scrollTop);
    }
    const wasAtBottom = atBottom();
    const transcriptTop = transcript.scrollTop;
    let playChanged = false;

    // The scene bar carries the party, their health, and whose turn it is, so a live update
    // swaps it when any of that changes. The music controls inside it are rebound after the
    // replacement by the music module's shared sync.
    const currentSceneBar = currentPlay.querySelector(".scene-bar");
    const freshSceneBar = freshPlay.querySelector(".scene-bar");
    if (currentSceneBar && freshSceneBar) {
      const freshSceneHtml = freshSceneBar.outerHTML;
      if (liveMarkup.scene !== freshSceneHtml) {
        liveMarkup.scene = freshSceneHtml;
        currentSceneBar.replaceWith(freshSceneBar);
        window.syncMusicControls?.();
        playChanged = true;
      }
    }

    const freshTranscriptHtml = freshTranscript.innerHTML;
    if (liveMarkup.transcript !== freshTranscriptHtml) {
      transcript.replaceChildren(
        ...Array.from(freshTranscript.childNodes, (node) => node.cloneNode(true)),
      );
      liveMarkup.transcript = freshTranscriptHtml;
      playChanged = true;
    }
    transcript.dataset.gmState = freshTranscript.dataset.gmState;
    transcript.dataset.lastEvent = freshTranscript.dataset.lastEvent;
    transcript.dataset.turnStatus = freshTranscript.dataset.turnStatus;
    transcript.dataset.showThinking = freshTranscript.dataset.showThinking;
    // The server renders the viewer's thinking preference; keep the class across the swap.
    transcript.classList.toggle(
      "show-hidden",
      freshTranscript.classList.contains("show-hidden") ||
        transcript.dataset.showThinking === "1",
    );

    // The encounter prompt, the advancement pause, the waiting note, and the resource and
    // action console sit between the chat and the composer. A live update triggered by
    // pinning or using an action must not close the palette the player is working in, so keep
    // its open state and search text across the swap.
    let consoleState = null;
    for (const selector of [
      ".encounter-turn",
      ".advancement-pause",
      ".turn-note",
      ".play-console",
    ]) {
      const current = currentPlay.querySelector(selector);
      const fresh = freshPlay.querySelector(selector);
      const freshMarkup = fresh?.outerHTML ?? "";
      if (liveOverlayMarkup.get(selector) === freshMarkup) continue;
      liveOverlayMarkup.set(selector, freshMarkup);
      if (selector === ".play-console" && current) {
        const panel = current.querySelector("[data-action-palette]");
        if (panel && !panel.hidden) {
          consoleState = {
            character: current.querySelector("[data-action-console]")?.dataset.character || "",
            search: current.querySelector("[data-action-search]")?.value || "",
            focused: current.contains(document.activeElement),
          };
        }
      }
      current?.remove();
      // The typing note stays in place, so the fresh waiting note goes above it.
      if (fresh) (selector === ".turn-note" && typingNote ? typingNote : composer).before(fresh);
      playChanged = true;
    }

    const currentSide = currentPlay.querySelector(".side");
    const freshSide = freshPlay.querySelector(".side");
    if (currentSide && freshSide) {
      if (liveMarkup.side !== freshSide.innerHTML) {
        liveMarkup.side = freshSide.innerHTML;
        currentSide.innerHTML = freshSide.innerHTML;
        playChanged = true;
        // The side panel carries the map and the roster, so their views need rebinding.
        window.initMapViews?.(document);
      }
      currentSide.classList.toggle(
        "in-encounter",
        freshSide.classList.contains("in-encounter"),
      );
    }

    const freshComposer = freshPlay.querySelector("#composer");
    if (freshComposer) {
      composer.action = freshComposer.action;
      composer.dataset.streamAction = freshComposer.dataset.streamAction;
      composer.dataset.playerName = freshComposer.dataset.playerName;
      composer.dataset.blocked = freshComposer.dataset.blocked;
      if (freshComposer.dataset.typingUrl) {
        composer.dataset.typingUrl = freshComposer.dataset.typingUrl;
        composer.dataset.viewerId = freshComposer.dataset.viewerId;
      }
      const freshTextarea = freshComposer.querySelector("textarea");
      if (freshTextarea) {
        textarea.placeholder = freshTextarea.placeholder;
        textarea.disabled = freshTextarea.disabled;
        textarea.readOnly = false;
      }
      const freshSubmit = freshComposer.querySelector('button[type="submit"]');
      if (freshSubmit) submit.disabled = freshSubmit.disabled;
      const tools = composer.querySelector(".composer-tools");
      const freshTools = freshComposer.querySelector(".composer-tools");
      if (tools && freshTools && liveMarkup.tools !== freshTools.innerHTML) {
        liveMarkup.tools = freshTools.innerHTML;
        tools.innerHTML = freshTools.innerHTML;
        playChanged = true;
      }
    }

    // The views outside Play are part of the same campaign state: the journal, roster, and
    // compendium can all change during a turn. Rebuild their contents in place so switching to
    // them after a reply does not show the state from before it. A hidden Settings view is
    // refreshed too, so a setting the GM changed mid-turn is current when the player opens it;
    // a visible one is left alone so unsaved form input is not wiped. A view whose server markup
    // did not change keeps its DOM, listeners, scroll position, and open tabs.
    for (const current of document.querySelectorAll(
      '.views > [data-view]:not([data-view="play"])',
    )) {
      if (current.dataset.view === "settings" && !current.hidden) continue;
      const view = current.dataset.view;
      const fresh = template.content.querySelector(`[data-view="${view}"]`);
      if (!fresh) continue;
      const freshMarkup = fresh.innerHTML;
      if (liveViewMarkup.get(view) === freshMarkup) continue;
      liveViewMarkup.set(view, freshMarkup);
      current.innerHTML = freshMarkup;
      window.initWorkspace?.(current);
      window.initMapViews?.(current);
      window.initDocumentUploads?.(current);
      if (!current.hidden) window.loadLazyViews?.(current);
    }
    if (playChanged) window.initWorkspace?.(currentPlay);
    if (consoleState) {
      const consoleEl = currentPlay.querySelector("[data-action-console]");
      const panel = consoleEl?.querySelector("[data-action-palette]");
      const toggle = consoleEl?.querySelector("[data-action-palette-toggle]");
      const search = consoleEl?.querySelector("[data-action-search]");
      if (
        consoleEl &&
        (consoleEl.dataset.character || "") === consoleState.character &&
        panel &&
        search
      ) {
        panel.hidden = false;
        toggle?.setAttribute("aria-expanded", "true");
        search.value = consoleState.search;
        search.dispatchEvent(new Event("input", { bubbles: true }));
        if (consoleState.focused) search.focus();
      }
    }
    // The GM's music cue lives on the play view, which applyLive does not replace. Keep the
    // existing workspace's data current, then hand the fresh mood to the player, which keeps
    // the current track when it still fits.
    const freshMood = freshPlay.dataset.musicMood || "";
    const freshSource = freshPlay.dataset.musicSource || "auto";
    const moodChanged =
      freshMood !== (currentPlay.dataset.musicMood || "") ||
      freshSource !== (currentPlay.dataset.musicSource || "auto");
    if (freshMood && moodChanged) {
      currentPlay.dataset.musicMood = freshMood;
      currentPlay.dataset.musicSource = freshSource;
      window.applyMusicState?.(freshMood, freshSource);
      window.syncMusicControls?.();
    }

    for (const id of selectedTabs) window.workspaceSelectTab?.(id);
    // The server already opened each panel on the character taking its turn. Keep a tab the
    // player picked by hand only while that default is unchanged; a new turn switches panels.
    for (const list of document.querySelectorAll("[data-character-tabs]")) {
      const before = characterTabs.find((state) => state.key === list.dataset.characterTabs);
      if (!before || !before.chosenCharacter) continue;
      if ((list.dataset.defaultCharacter || "") !== before.defaultCharacter) continue;
      const tab = Array.from(list.querySelectorAll('[role="tab"]'), (candidate) => candidate).find(
        (candidate) => candidate.dataset.character === before.chosenCharacter,
      );
      if (!tab || !list.selectTab) continue;
      list.selectTab(tab, false);
      list.dataset.chosenCharacter = before.chosenCharacter;
    }
    for (const [id, top] of scrolls) {
      const element = document.getElementById(id);
      if (element && element !== transcript) element.scrollTop = top;
    }
    transcript.scrollTop = wasAtBottom ? transcript.scrollHeight : transcriptTop;
    followBottom = wasAtBottom;
    updateJump();
    return true;
  };

  let liveRefresh = null;
  let mapTimer = null;
  const refreshLive = async ({ focusComposer = false, message = "" } = {}) => {
    if (!liveUrl) return false;
    try {
      const response = await fetch(liveUrl, {
        credentials: "same-origin",
        headers: { Accept: "text/html" },
      });
      if (response.status === 409) {
        // The campaign moved to the setup or death screen, which has no live region. A normal
        // reload shows that screen and stops the stream from asking for a fragment again.
        window.location.reload();
        return false;
      }
      if (!response.ok || response.redirected) return false;
      if (!applyLive(await response.text())) return false;
    } catch {
      return false;
    }
    errorBox.hidden = true;
    if (message) showError(message);
    if (focusComposer && !textarea.disabled) textarea.focus();
    return true;
  };

  // One update at a time: the stream and the status poll can both decide a turn is over.
  const settle = async (options = {}) => {
    if (liveRefresh) return liveRefresh;
    liveRefresh = (async () => {
      if (mapTimer) {
        clearTimeout(mapTimer);
        mapTimer = null;
      }
      if (await refreshLive(options)) return;
      // A page that cannot update in place falls back to the old reload path.
      if (options.focusComposer) rememberFocus();
      if (options.message) sessionStorage.setItem(FLASH_KEY, options.message);
      reload();
    })();
    try {
      await liveRefresh;
    } finally {
      liveRefresh = null;
    }
  };

  // Ending a turn opens no GM reply, so the button posts and the page stays put; the live
  // views then take the server's state. Ending can start the next character's turn at once, so
  // the button locks for the request, and a refusal keeps the page with the server's reason.
  async function endTurn(form) {
    if (form.dataset.ending) return;
    form.dataset.ending = "1";
    window.cygnusBusy?.mark(form);
    errorBox.hidden = true;
    // Hold the live stream while the request lands; settle() then fetches the finished state.
    localTurn = true;
    let message = "";
    try {
      const response = await fetch(form.action, {
        method: "POST",
        body: new FormData(form),
        credentials: "same-origin",
      });
      if (!response.ok && !response.redirected) {
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        message =
          page.querySelector('main p[role="alert"]')?.textContent.trim() ||
          "Could not end the turn. Try again.";
      }
    } catch {
      message = "Could not end the turn. Try again.";
    } finally {
      delete form.dataset.ending;
      localTurn = false;
    }
    // Keep the button's spinner until the fresh state is on the page. A refusal leaves this
    // form in place, so it becomes pressable again with the server's reason beside it.
    await settle({ focusComposer: true, message });
    window.cygnusBusy?.clear(form);
  }

  // While a reply streams, ask the server whether the turn is still running. A stream can die
  // without ending, or fall silent behind a stalling provider, and the page would then sit on a
  // disabled composer while the turn is long finished. The poll notices and updates the page in
  // place, the same way every other turn ends. The first check waits, so a turn that has not
  // been recorded yet is never mistaken for a finished one.
  const STATUS_POLL_MS = 5000;
  const STATUS_FIRST_MS = 10000;
  const statusUrl = document.querySelector("[data-status-url]")?.dataset.statusUrl;
  let stopWatching = null;
  const watchTurn = () => {
    if (!statusUrl) return;
    stopWatching?.();
    let stopped = false;
    let timer = null;
    stopWatching = () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      timer = null;
    };
    const tick = async () => {
      timer = null;
      if (stopped) return;
      try {
        const response = await fetch(statusUrl, {
          credentials: "same-origin",
          headers: { Accept: "application/json" },
        });
        if (response.ok) {
          const { status } = await response.json();
          if (stopped) return;
          if (status !== "busy") {
            stopped = true;
            stopWatching = null;
            settle({ focusComposer: true });
            return;
          }
        }
      } catch {
        // A failed poll is not fatal: the stream may still be alive, so try again.
      }
      if (!stopped) timer = setTimeout(tick, STATUS_POLL_MS);
    };
    timer = setTimeout(tick, STATUS_FIRST_MS);
  };
  const stopWatch = () => {
    stopWatching?.();
    stopWatching = null;
  };

  // Redraw the map while the GM works, so an encounter being built appears as it is built: the
  // board, the joining sides, initiative, and every placement. Redraws are throttled, and the
  // live update when the turn ends replaces the panel with the server's final state anyway.
  const MAP_REFRESH_MS = 2500;
  const mapUrl = document.querySelector("[data-map-url]")?.dataset.mapUrl;
  const refreshMap = () => {
    if (!mapUrl || mapTimer) return;
    mapTimer = setTimeout(async () => {
      mapTimer = null;
      try {
        const response = await fetch(mapUrl, {
          credentials: "same-origin",
          headers: { Accept: "text/html" },
        });
        if (!response.ok) return;
        const template = document.createElement("template");
        template.innerHTML = (await response.text()).trim();
        const fresh = template.content.querySelector(".map-panel");
        const current = document.querySelector(".map-panel");
        if (!fresh || !current) return;
        const selected = current.querySelector('[role="tab"][aria-selected="true"]')?.id || "";
        current.replaceWith(fresh);
        fresh
          .closest(".side")
          ?.classList.toggle("in-encounter", Boolean(fresh.querySelector("#panel-encounter")));
        // The roster lives in the location dialog's fetched body; update its copy while the
        // dialog is open so a placement made mid-turn stays current.
        const freshRoster = template.content.querySelector("[data-map-roster]");
        const locationDialog = document.getElementById("dialog-location");
        const locationBody = locationDialog?.open
          ? locationDialog.querySelector("[data-location-body]")
          : null;
        const currentRoster = locationBody?.querySelector("[data-map-roster]");
        if (locationBody && freshRoster) {
          if (currentRoster) currentRoster.replaceWith(freshRoster);
          else locationBody.append(freshRoster);
        } else if (locationBody) {
          currentRoster?.remove();
        }
        window.initWorkspaceTabs?.(fresh);
        if (selected) window.workspaceSelectTab?.(selected);
        window.initMapViews?.(fresh);
      } catch {
        // A failed redraw is harmless: the next one, or the live update at the end, catches up.
      }
    }, MAP_REFRESH_MS);
  };

  composer.addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = textarea.value.trim();
    if (!text) return;

    const draft = textarea.value;
    const data = new FormData(composer);
    errorBox.hidden = true;
    textarea.value = "";
    stopTyping();
    localTurn = true;
    setBusy(true);
    watchTurn();
    // Disabling the Send button drops focus, so move it back to the message box.
    textarea.focus();

    // Sending is an explicit request to see the reply, so pin the newest messages even when
    // the reader had scrolled up to re-read something first. The first streamed event can be
    // a moment away, and the transcript must not sit above the new bubbles.
    const player = addBubble("user", `${composer.dataset.playerName} (you)`);
    player.content.textContent = text;
    const reply = addBubble("assistant", "Cygnus");
    pinBottom();
    const attempt = { started: false };

    try {
      await playTurn(composer.dataset.streamAction, data, reply, attempt);
      stopWatch();
      await settle({ focusComposer: true });
    } catch (error) {
      stopWatch();
      if (attempt.started) {
        await settle({ focusComposer: true });
        return;
      }
      player.bubble.remove();
      reply.bubble.remove();
      textarea.value = draft;
      showError(error instanceof TurnFailure ? error.message : NOT_SAVED);
      setBusy(false);
      textarea.focus();
    } finally {
      localTurn = false;
    }
  });

  // Answers to the GM's prompt. The answer is stored before the reply continues, so a failure
  // leaves the server's state correct; the live update shows that state with a Continue button.
  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if (form.hasAttribute("data-encounter-end")) {
      event.preventDefault();
      await endTurn(form);
      return;
    }
    if (!form.hasAttribute("data-pending-action") && !form.hasAttribute("data-encounter-turn")) return;
    event.preventDefault();
    const data = new FormData(form);
    const kind = data.get("kind");
    const answer = String(data.get("content") || "").trim();
    if ((kind === "text" || kind === "choice") && !answer) {
      window.cygnusBusy?.clear(form);
      return;
    }

    // Encounter turn forms have no pending block, so their own controls are disabled instead.
    const pendingBlock = form.closest("[data-pending]");
    const controls = (pendingBlock ?? form).querySelectorAll("button, textarea");
    for (const control of controls) control.disabled = true;
    // The opening starts by itself. Once it is under way its Continue prompt is stale, and a
    // button beside the working GM reads as a second action, so hide the prompt until the turn
    // is saved. A turn that could not start brings it back below.
    if (form.hasAttribute("data-auto-start") && pendingBlock) pendingBlock.hidden = true;
    localTurn = true;
    setGmState("busy");
    watchTurn();
    const reply = addBubble("assistant", "Cygnus");
    pinBottom();
    const attempt = { started: false };
    try {
      await playTurn(form.action, data, reply, attempt);
      stopWatch();
      await settle({ focusComposer: true });
    } catch (error) {
      stopWatch();
      // An opening that could not start stays on the page with its Continue button, rather than
      // updating into another automatic start.
      if (form.hasAttribute("data-auto-start") && !attempt.started) {
        reply.bubble.remove();
        if (pendingBlock) pendingBlock.hidden = false;
        showError(error instanceof TurnFailure ? error.message : "The GM's reply did not finish. Try again.");
        for (const control of controls) control.disabled = false;
        setGmState("waiting");
        return;
      }
      // Once the stream started, the server has recorded the failure and the live update shows
      // it, so only a failure before the stream needs the message beside the restored state.
      const message =
        attempt.started
          ? ""
          : error instanceof TurnFailure
            ? error.message
            : "The GM's reply did not finish. Try again.";
      await settle({ focusComposer: true, message });
    } finally {
      localTurn = false;
      // A form the live refresh did not replace can be tried again.
      window.cygnusBusy?.clear(form);
    }
  });

  // Every player's page watches the campaign, not just the page that started the turn. When the
  // newest event or whose turn it is changes, the page reloads its views in place, so a turn by
  // another player appears without a manual refresh. A server-sent event stream carries the
  // change as soon as it is written; a browser without EventSource falls back to checking.
  const GM_WORKING = "The GM is working...";
  const setGmWorking = (text) => {
    const label = document.querySelector("[data-gm-working-text]");
    if (label) label.textContent = text || GM_WORKING;
  };
  const setGmReply = (text) => {
    let content = document.querySelector("[data-gm-reply]");
    if (!text) {
      content?.remove();
      return;
    }
    if (!content) {
      const bubble = document.querySelector("[data-gm-working]");
      if (!bubble) return;
      content = document.createElement("div");
      content.className = "content";
      content.setAttribute("data-gm-reply", "");
      bubble.querySelector(".turn-status")?.before(content);
    }
    if (content.dataset.raw !== text) {
      content.dataset.raw = text;
      content.innerHTML = renderMarkdown(text);
      scrollDown();
    }
  };

  let pendingSnapshot = null;
  const applySnapshot = (latest) => {
    applyTyping(latest.typing);
    if (localTurn) return;
    const status = String(latest.status || "");
    const running = Boolean(latest.running);
    if (running) {
      setGmWorking(String(latest.activity || ""));
      setGmReply(String(latest.reply || ""));
    }
    if (liveRefresh) {
      // Keep the newest state for once the update in flight finishes.
      pendingSnapshot = latest;
      return;
    }
    const eventChanged = Number(latest.event || 0) !== Number(transcript.dataset.lastEvent || 0);
    const statusChanged = status !== (transcript.dataset.turnStatus || "");
    // A running turn must carry its working line, and a finished one must replace it with the
    // stored message or the pending prompt in a fresh view.
    const working = document.querySelector("[data-gm-working]");
    const workingChanged = running ? !working : Boolean(working);
    if (!eventChanged && !statusChanged && !workingChanged) return;
    refreshLive().finally(() => {
      const next = pendingSnapshot;
      pendingSnapshot = null;
      if (next) applySnapshot(next);
    });
  };

  const eventsUrl = document.querySelector("[data-events-url]")?.dataset.eventsUrl;
  if (eventsUrl && window.EventSource) {
    const source = new EventSource(eventsUrl);
    source.addEventListener("message", (event) => {
      try {
        applySnapshot(JSON.parse(event.data));
      } catch {
        // A malformed event is ignored; the next snapshot is a full one.
      }
    });
  } else if (statusUrl) {
    const LIVE_POLL_MS = 2500;
    const pollCampaign = async () => {
      if (!localTurn && !liveRefresh) {
        try {
          const response = await fetch(statusUrl, {
            credentials: "same-origin",
            headers: { Accept: "application/json" },
          });
          if (response.ok) applySnapshot(await response.json());
        } catch {
          // A failed check is harmless; the next one catches up.
        }
      }
      window.setTimeout(pollCampaign, LIVE_POLL_MS);
    };
    window.setTimeout(pollCampaign, LIVE_POLL_MS);
  }

  if (sessionStorage.getItem(FOCUS_KEY)) {
    sessionStorage.removeItem(FOCUS_KEY);
    // A pending prompt disables the message box, so there is nothing to focus.
    if (!textarea.disabled) textarea.focus();
  }

  const flashed = sessionStorage.getItem(FLASH_KEY);
  if (flashed) {
    sessionStorage.removeItem(FLASH_KEY);
    showError(flashed);
  }

  // The campaign's opening starts on its own once the character exists: the player waits for it.
  const autoStart = document.querySelector("form[data-auto-start]");
  if (autoStart) autoStart.requestSubmit();
})();
