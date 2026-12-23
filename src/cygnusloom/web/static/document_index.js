(() => {
  // Automatic source-document indexing runs after upload, on the server. The global banner and
  // the Settings rows render the state the page was built with; this poll keeps the banner
  // current and reloads or offers a reload when indexing finishes, so newly extracted character
  // options appear without the user hunting for a refresh button. It never reloads over
  // unsaved form input.
  const panel = document.querySelector("[data-document-index-progress]");
  if (!panel) return;
  const statusUrl = panel.dataset.documentStatusUrl;
  if (!statusUrl) return;
  if (panel.hidden && panel.dataset.documentActive !== "1") return;

  const title = panel.querySelector("[data-document-index-title]");
  const list = panel.querySelector("[data-document-index-list]");
  const note = panel.querySelector("[data-document-index-note]");
  const dismiss = panel.querySelector("[data-document-index-dismiss]");
  const spinner = panel.querySelector(".spinner");
  let timer = null;
  let failures = 0;
  let stopped = false;

  const progressPercent = (progress) =>
    progress === null || progress === undefined
      ? null
      : Math.max(0, Math.min(100, Math.round(Number(progress) * 100)));

  const renderRow = (doc) => {
    const row = document.createElement("li");
    row.className = "document-index-row";
    const name = document.createElement("span");
    name.className = "document-index-name";
    name.textContent = doc.name || "Source document";
    const detail = document.createElement("span");
    detail.className = "muted document-index-detail";
    const stage = doc.stage || (doc.status === "queued" ? "Waiting to start" : "Indexing");
    detail.textContent = doc.detail ? `${stage} · ${doc.detail}` : stage;
    const bar = document.createElement("progress");
    bar.max = 100;
    bar.dataset.documentIndexBar = "";
    const percent = progressPercent(doc.progress);
    if (percent === null) {
      bar.setAttribute("data-indeterminate", "");
    } else {
      bar.value = percent;
    }
    const percentLabel = document.createElement("span");
    percentLabel.className = "document-index-percent";
    percentLabel.textContent = percent === null ? "" : `${percent}%`;
    row.append(name, detail, bar, percentLabel);
    return row;
  };

  const formIsDirty = () => {
    if (document.activeElement && ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
      return true;
    }
    for (const form of document.querySelectorAll(".views form")) {
      for (const field of form.elements) {
        if (!field || field.disabled) continue;
        if (["hidden", "submit", "button", "reset"].includes(field.type)) continue;
        if (field.type === "file") {
          if (field.files && field.files.length) return true;
          continue;
        }
        if (field.type === "checkbox" || field.type === "radio") {
          if (field.checked !== field.defaultChecked) return true;
          continue;
        }
        if (field.tagName === "SELECT") {
          for (const option of field.options) {
            if (option.selected !== option.defaultSelected) return true;
          }
          continue;
        }
        if (typeof field.value === "string" && field.value !== field.defaultValue) return true;
      }
    }
    return false;
  };

  const actionButton = (label, onClick) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = label;
    button.addEventListener("click", onClick);
    return button;
  };

  const finish = (docs) => {
    stopped = true;
    if (timer) window.clearTimeout(timer);
    if (list) list.replaceChildren();
    if (note) note.replaceChildren();
    panel.hidden = false;
    panel.classList.add("is-done");
    if (spinner) spinner.hidden = true;
    if (dismiss) dismiss.hidden = false;
    const failed = docs.filter((doc) => doc.status === "failed");
    panel.classList.toggle("is-error", failed.length > 0);
    if (failed.length) {
      title.textContent = `${failed.length} source document${failed.length === 1 ? "" : "s"} could not be indexed`;
      note.textContent = failed
        .map((doc) => `${doc.name}: ${doc.error || "indexing failed"}`)
        .join(" ");
      note.append(
        " ",
        actionButton("Open Settings", () => {
          const settings = document.querySelector('[data-view-target="settings"]');
          if (settings) settings.click();
          else window.location.reload();
          panel.hidden = true;
        }),
      );
      note.hidden = false;
      return;
    }
    const optionCount = docs.reduce((sum, doc) => sum + Number(doc.options || 0), 0);
    const message = optionCount
      ? `Source documents are indexed. ${optionCount.toLocaleString("en-US")} character option${optionCount === 1 ? "" : "s"} available.`
      : "Source documents are indexed.";
    if (!formIsDirty()) {
      window.location.reload();
      return;
    }
    title.textContent = "Source documents are indexed";
    note.textContent = `${message} Reload to use the updated options.`;
    note.append(" ", actionButton("Reload page", () => window.location.reload()));
    note.hidden = false;
  };

  const poll = async () => {
    if (stopped) return;
    try {
      const response = await fetch(statusUrl, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!response.ok) throw new Error("status request failed");
      const payload = await response.json();
      failures = 0;
      const docs = Array.isArray(payload.documents) ? payload.documents : [];
      const active = docs.filter((doc) => doc.status === "queued" || doc.status === "working");
      if (!active.length) {
        finish(docs);
        return;
      }
      panel.hidden = false;
      panel.classList.remove("is-done", "is-error");
      if (spinner) spinner.hidden = false;
      if (dismiss) dismiss.hidden = true;
      if (title) {
        title.textContent = `Indexing ${active.length} source document${active.length === 1 ? "" : "s"}…`;
      }
      if (list) list.replaceChildren(...active.map(renderRow));
      if (note) {
        note.hidden = true;
        note.replaceChildren();
      }
    } catch {
      failures += 1;
      if (failures >= 5) {
        stopped = true;
        return;
      }
    }
    timer = window.setTimeout(poll, 1200);
  };

  dismiss?.addEventListener("click", () => {
    stopped = true;
    if (timer) window.clearTimeout(timer);
    panel.hidden = true;
  });
  window.setTimeout(poll, 600);
})();
