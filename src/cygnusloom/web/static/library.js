(() => {
  const panel = document.querySelector("[data-library-compile-status]");
  if (!panel) return;
  const statusUrl = panel.dataset.statusUrl;
  if (!statusUrl) return;
  const title = panel.querySelector("[data-library-compile-title]");
  const list = panel.querySelector("[data-library-compile-list]");
  let failures = 0;

  const renderRow = (variant) => {
    const row = document.createElement("li");
    row.className = "document-index-row";
    const name = document.createElement("span");
    name.className = "document-index-name";
    name.textContent = `${variant.name} · ${variant.rule_set_id}`;
    const detail = document.createElement("span");
    detail.className = "muted document-index-detail";
    const stage = variant.stage || (variant.status === "queued" ? "Waiting to start" : "Compiling");
    detail.textContent = variant.detail ? `${stage} · ${variant.detail}` : stage;
    const bar = document.createElement("progress");
    bar.max = 100;
    bar.dataset.documentIndexBar = "";
    const value =
      variant.progress === null || variant.progress === undefined
        ? null
        : Math.max(0, Math.min(100, Math.round(Number(variant.progress) * 100)));
    if (value === null) bar.setAttribute("data-indeterminate", "");
    else bar.value = value;
    row.append(name, detail, bar);
    return row;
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
        (variant) => variant.status === "queued" || variant.status === "pending" || variant.status === "working",
      );
      if (!active.length) {
        window.location.reload();
        return;
      }
      if (title) {
        title.textContent = `Compiling ${active.length} library document${active.length === 1 ? "" : "s"}…`;
      }
      if (list) list.replaceChildren(...active.map(renderRow));
    } catch {
      failures += 1;
      if (failures >= 5) return;
    }
    window.setTimeout(poll, 1200);
  };

  window.setTimeout(poll, 600);
})();
