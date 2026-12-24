(() => {
  // Library page: dialogs, the item filter, and live compile progress. Compilation runs in
  // the background; while a job is active the detail pane updates in place, and the page
  // reloads when the queue empties so finished and failed variants show their actions.
  const dialogs = [...document.querySelectorAll("dialog.app-dialog")];
  const dialogOpeners = new Map();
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
  document.querySelectorAll("[data-dialog-open]").forEach((button) => {
    button.addEventListener("click", () => {
      const dialog = document.getElementById(button.dataset.dialogOpen);
      if (!dialog) return;
      dialogOpeners.set(dialog, button);
      if (!dialog.open) dialog.showModal();
      dialog.scrollTop = 0;
    });
  });
  document.querySelectorAll("dialog [data-dialog-close]").forEach((button) => {
    button.addEventListener("click", () => button.closest("dialog")?.close());
  });
  dialogs.forEach((dialog) => {
    closeOnBackdropClick(dialog);
    dialog.addEventListener("close", () => dialogOpeners.get(dialog)?.focus());
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const open = dialogs.find((dialog) => dialog.open);
    if (!open) return;
    event.preventDefault();
    open.close();
  });
  // A refused form re-renders with its dialog marked data-auto-open and the user's input
  // still inside it.
  document.querySelectorAll("dialog[data-auto-open]").forEach((dialog) => {
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
  });

  const filter = document.querySelector("[data-library-filter]");
  if (filter) {
    const items = [...document.querySelectorAll(".library-item")];
    const groups = [...document.querySelectorAll("[data-library-group]")];
    const empty = document.querySelector("[data-library-filter-empty]");
    const apply = () => {
      const query = filter.value.trim().toLowerCase();
      let shown = 0;
      for (const item of items) {
        const name = item.querySelector(".library-item-name")?.textContent.toLowerCase() || "";
        const match = !query || name.includes(query);
        item.hidden = !match;
        if (match) shown += 1;
      }
      for (const group of groups) {
        group.hidden = ![...group.querySelectorAll(".library-item")].some((item) => !item.hidden);
      }
      if (empty) empty.hidden = shown > 0 || !query;
    };
    filter.addEventListener("input", apply);
    apply();
  }

  const watch = document.querySelector("[data-library-watch]");
  if (watch && watch.dataset.libraryActive === "1") {
    const statusUrl = watch.dataset.libraryStatusUrl;
    let failures = 0;
    const update = (variant) => {
      const id = variant.variant_id;
      const card = document.querySelector(`[data-library-variant-card="${id}"]`);
      const pill = document.querySelector(`[data-library-variant-pill="${id}"]`);
      const label = document.querySelector(`[data-library-variant-label="${id}"]`);
      const clock = document.querySelector(`[data-library-variant-clock="${id}"]`);
      const pillSpinner = document.querySelector(`[data-library-variant-spinner="${id}"]`);
      const stageSpinner = document.querySelector(
        `[data-library-variant-stage-spinner="${id}"]`,
      );
      const percentElement = document.querySelector(`[data-library-variant-percent="${id}"]`);
      const progress = document.querySelector(`[data-library-variant-progress="${id}"]`);
      const stage = document.querySelector(`[data-library-variant-stage="${id}"]`);
      const detail = document.querySelector(`[data-library-variant-detail="${id}"]`);
      const working = variant.status === "working";
      const raw = variant.progress;
      const percent =
        raw === null || raw === undefined
          ? null
          : Math.max(0, Math.min(100, Math.round(Number(raw) * 100)));
      if (card) {
        card.classList.toggle("compiling", working);
        card.classList.toggle("queued", !working);
      }
      if (pill) {
        pill.classList.toggle("compiling", working);
        pill.classList.toggle("queued", !working);
      }
      if (label) label.textContent = working ? "Compiling" : "Queued";
      if (clock) clock.hidden = working;
      if (pillSpinner) pillSpinner.hidden = !working;
      if (stageSpinner) stageSpinner.hidden = !working;
      if (progress) {
        progress.hidden = !working;
        if (percent === null) progress.removeAttribute("value");
        else progress.value = percent;
      }
      if (percentElement) {
        percentElement.hidden = !working;
        percentElement.textContent = percent === null ? "…" : `${percent}%`;
      }
      if (stage) stage.textContent = variant.stage || (working ? "Compiling" : "Waiting to start");
      if (detail) detail.textContent = variant.detail ? `· ${variant.detail}` : "";
    };
    const poll = async () => {
      try {
        const response = await fetch(statusUrl, {
          headers: { Accept: "application/json" },
          cache: "no-store",
        });
        if (!response.ok) throw new Error("status request failed");
        const payload = await response.json();
        failures = 0;
        const variants = Array.isArray(payload.variants) ? payload.variants : [];
        const active = variants.filter(
          (variant) =>
            variant.status === "queued" ||
            variant.status === "pending" ||
            variant.status === "working",
        );
        if (!active.length) {
          // Do not reload over an open dialog or a form the user is filling in.
          if (document.querySelector("dialog[open]")) {
            window.setTimeout(poll, 1500);
            return;
          }
          window.location.reload();
          return;
        }
        active.forEach(update);
      } catch {
        failures += 1;
        if (failures >= 5) return;
      }
      window.setTimeout(poll, 1200);
    };
    window.setTimeout(poll, 600);
  }
})();
