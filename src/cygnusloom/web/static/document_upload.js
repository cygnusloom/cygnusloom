(() => {
  // Source document uploads show their progress and price before anything is charged. The
  // chosen files are uploaded to the quote endpoint, which reads and indexes them and keeps
  // them under a token. The form then shows each file, the exact credit cost, and the balance
  // left after the upload; confirming posts the token instead of sending the files again.
  const initDocumentUploads = (root = document) => {
  const forms = root.querySelectorAll("form[data-document-upload]");
  if (!forms.length) return;

  const formatSize = (bytes) => {
    if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
    const units = ["B", "KB", "MB", "GB"];
    let value = bytes;
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
      value /= 1024;
      unit += 1;
    }
    const digits = unit === 0 ? 0 : value >= 10 ? 0 : 1;
    return `${value.toFixed(digits)} ${units[unit]}`;
  };

  const formatNumber = (value) => Number(value || 0).toLocaleString("en-US");
  const creditLabel = (value) => `${formatNumber(value)} credit${Number(value) === 1 ? "" : "s"}`;
  const fileCountLabel = (count) => `${count} ${count === 1 ? "document" : "documents"}`;
  const kindLabel = (kind) =>
    kind === "pdf" ? "PDF" : kind === "markdown" ? "Markdown" : "Text";

  const spinner = () => {
    const element = document.createElement("span");
    element.className = "spinner";
    element.setAttribute("aria-hidden", "true");
    return element;
  };

  for (const form of forms) {
    if (form.dataset.documentUploadReady === "1") continue;
    const input = form.querySelector('input[type="file"]');
    const quoteUrl = form.dataset.documentQuoteUrl;
    if (!input || !quoteUrl) continue;
    const statusBox = form.querySelector("[data-upload-status]");
    const statusLine = form.querySelector("[data-upload-status-line]");
    const progress = form.querySelector("[data-upload-progress]");
    const fileList = form.querySelector("[data-upload-files]");
    const costLine = form.querySelector("[data-upload-cost]");
    const errorLine = form.querySelector("[data-upload-error]");
    const tokenInput = form.querySelector("[data-upload-token]");
    const confirmInput = form.querySelector("[data-upload-confirm]");
    const csrf = form.querySelector('input[name="csrf_token"]');
    const modelControl = form.querySelector('select[name="model"], input[name="model"]');
    const quoteFields = [...form.querySelectorAll("[data-quote-field]")];
    const repriceControls = new Set([modelControl, ...quoteFields].filter(Boolean));
    const submit = form.querySelector('button[type="submit"]');
    const showCredits = form.dataset.showCredits === "1";
    if (
      !statusBox ||
      !statusLine ||
      !progress ||
      !fileList ||
      !costLine ||
      !errorLine ||
      !tokenInput ||
      !confirmInput ||
      !csrf ||
      !submit
    ) {
      continue;
    }

    form.dataset.documentUploadReady = "1";
    const idleLabel = submit.textContent.trim() || "Upload";
    let generation = 0;
    let current = null;
    // idle | checking | quoted | reprice | error
    let phase = "idle";
    let quote = null;
    let repricePending = false;
    let sending = false;

    const setStatus = (text, { busy = false } = {}) => {
      statusLine.replaceChildren();
      if (busy) statusLine.append(spinner());
      if (text) {
        const label = document.createElement("span");
        label.textContent = text;
        statusLine.append(label);
      }
      statusLine.hidden = !text;
    };

    const showProgress = (value) => {
      progress.hidden = false;
      progress.max = 100;
      if (value === null) progress.removeAttribute("value");
      else progress.value = value;
    };

    const hideProgress = () => {
      progress.hidden = true;
      progress.value = 0;
    };

    const setButton = (label, disabled) => {
      submit.textContent = label;
      submit.disabled = disabled;
    };

    const clearQuote = () => {
      quote = null;
      tokenInput.value = "";
      confirmInput.value = "";
      costLine.hidden = true;
      costLine.textContent = "";
      costLine.classList.remove("upload-cost-error");
      errorLine.hidden = true;
      errorLine.textContent = "";
    };

    const abort = () => {
      generation += 1;
      if (current?.xhr) {
        try {
          current.xhr.abort();
        } catch {
          // The request had already finished.
        }
      }
      current = null;
    };

    const renderFiles = (files, details) => {
      fileList.replaceChildren();
      fileList.hidden = files.length === 0;
      files.forEach((file, index) => {
        const row = document.createElement("li");
        row.className = "upload-file";
        const name = document.createElement("span");
        name.className = "upload-file-name";
        name.textContent = file.name;
        const meta = document.createElement("span");
        meta.className = "upload-file-meta";
        const detail = details?.[index];
        if (detail) {
          const parts = [
            kindLabel(detail.kind),
            ...(detail.pages ? [`${formatNumber(detail.pages)} pages`] : []),
            `${formatNumber(detail.characters)} characters`,
          ];
          if (showCredits) {
            parts.push(detail.credits > 0 ? creditLabel(detail.credits) : "Free");
          }
          meta.textContent = parts.join(" · ");
        } else {
          meta.textContent = formatSize(file.size);
        }
        row.append(name, meta);
        fileList.append(row);
      });
    };

    const quoteError = (xhr) => {
      try {
        const payload = JSON.parse(xhr.responseText);
        if (payload && typeof payload.error === "string" && payload.error) return payload.error;
      } catch {
        // Not a JSON refusal; use a general message below.
      }
      if (xhr.status === 413) return "That upload is too large for the server.";
      if (xhr.status === 403) return "The page has expired. Reload it and try again.";
      return `The upload could not be checked (HTTP ${xhr.status}).`;
    };

    const handleError = (message) => {
      phase = "error";
      quote = null;
      current = null;
      tokenInput.value = "";
      confirmInput.value = "";
      hideProgress();
      setStatus("");
      costLine.hidden = true;
      errorLine.textContent = message;
      errorLine.hidden = false;
      // Without a quote the form can still be submitted; a paid upload then asks on the server.
      setButton(idleLabel, false);
    };

    const afterQuote = (payload) => {
      quote = payload;
      phase = "quoted";
      tokenInput.value = payload.token || "";
      confirmInput.value = payload.token ? "1" : "";
      renderFiles([...input.files], payload.documents);
      hideProgress();
      errorLine.hidden = true;
      const count = payload.documents.length;
      setStatus(`${fileCountLabel(count)} checked.`);
      const total = Number(payload.total || 0);
      const balance = Number(payload.balance || 0);
      costLine.classList.remove("upload-cost-error");
      if (!showCredits) {
        costLine.hidden = true;
        setButton(idleLabel, false);
      } else if (total <= 0) {
        costLine.hidden = false;
        costLine.textContent = "No credits will be charged for these documents.";
        setButton(idleLabel, false);
      } else if (!payload.affordable) {
        costLine.hidden = false;
        costLine.textContent = `Cost: ${creditLabel(total)}, but your balance is ${creditLabel(balance)}. An administrator can add credits.`;
        costLine.classList.add("upload-cost-error");
        setButton(`${idleLabel} · ${creditLabel(total)}`, true);
      } else {
        costLine.hidden = false;
        costLine.textContent = `Cost: ${creditLabel(total)}. Your balance is ${creditLabel(balance)}; ${creditLabel(balance - total)} will remain.`;
        setButton(`${idleLabel} · ${creditLabel(total)}`, false);
      }
      if (repricePending && modelControl) {
        repricePending = false;
        reprice();
      }
    };

    const uploadFiles = (files) => {
      abort();
      clearQuote();
      hideProgress();
      phase = "checking";
      repricePending = false;
      const myGeneration = generation;
      statusBox.hidden = false;
      renderFiles(files, null);
      showProgress(0);
      setStatus(`Uploading ${fileCountLabel(files.length)}…`, { busy: true });
      setButton("Checking documents…", true);

      const body = new FormData();
      body.append("csrf_token", csrf.value);
      if (modelControl) body.append("model", modelControl.value || "");
      for (const extra of quoteFields) {
        if (extra !== modelControl) body.append(extra.name, extra.value || "");
      }
      for (const file of files) body.append("file", file, file.name);

      const xhr = new XMLHttpRequest();
      current = { xhr, generation: myGeneration };
      xhr.open("POST", quoteUrl, true);
      xhr.setRequestHeader("Accept", "application/json");
      xhr.upload.onprogress = (event) => {
        if (myGeneration !== generation || !event.lengthComputable || event.total <= 0) return;
        const percent = Math.min(100, Math.round((event.loaded / event.total) * 100));
        showProgress(percent);
        setStatus(
          `Uploading ${fileCountLabel(files.length)}… ${percent}% (${formatSize(event.loaded)} of ${formatSize(event.total)})`,
          { busy: true },
        );
      };
      xhr.upload.onload = () => {
        if (myGeneration !== generation) return;
        showProgress(null);
        setStatus(`Reading and indexing ${fileCountLabel(files.length)}…`, { busy: true });
      };
      xhr.onload = () => {
        if (myGeneration !== generation) return;
        current = null;
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            const payload = JSON.parse(xhr.responseText);
            if (!payload || typeof payload !== "object" || !payload.token) {
              throw new Error("missing quote");
            }
            afterQuote(payload);
            return;
          } catch {
            handleError("The upload could not be checked. Reload the page and try again.");
            return;
          }
        }
        handleError(quoteError(xhr));
      };
      xhr.onerror = () => {
        if (myGeneration !== generation) return;
        current = null;
        handleError(
          "The upload could not reach the server. Check your connection and try again.",
        );
      };
      xhr.send(body);
    };

    const reprice = () => {
      if (!tokenInput.value) return;
      const token = tokenInput.value;
      abort();
      const myGeneration = generation;
      phase = "reprice";
      errorLine.hidden = true;
      costLine.hidden = true;
      hideProgress();
      setStatus("Updating price…", { busy: true });
      setButton("Updating price…", true);

      const body = new FormData();
      body.append("csrf_token", csrf.value);
      body.append("upload_token", token);
      body.append("model", modelControl ? modelControl.value || "" : "");
      for (const extra of quoteFields) {
        if (extra !== modelControl) body.append(extra.name, extra.value || "");
      }

      const xhr = new XMLHttpRequest();
      current = { xhr, generation: myGeneration };
      xhr.open("POST", quoteUrl, true);
      xhr.setRequestHeader("Accept", "application/json");
      xhr.onload = () => {
        if (myGeneration !== generation) return;
        current = null;
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            const payload = JSON.parse(xhr.responseText);
            if (!payload || typeof payload !== "object" || !payload.token) {
              throw new Error("missing quote");
            }
            afterQuote(payload);
            return;
          } catch {
            handleError("The price could not be updated. Reload the page and try again.");
            return;
          }
        }
        handleError(quoteError(xhr));
      };
      xhr.onerror = () => {
        if (myGeneration !== generation) return;
        current = null;
        handleError("The price could not be updated. Check your connection and try again.");
      };
      xhr.send(body);
    };

    const reset = () => {
      abort();
      phase = "idle";
      quote = null;
      repricePending = false;
      sending = false;
      current = null;
      input.disabled = false;
      hideProgress();
      setStatus("");
      clearQuote();
      statusBox.hidden = true;
      fileList.replaceChildren();
      fileList.hidden = true;
      setButton(idleLabel, false);
    };

    input.addEventListener("change", () => {
      const files = [...input.files];
      if (!files.length) {
        reset();
        return;
      }
      uploadFiles(files);
    });

    for (const control of repriceControls) {
      control.addEventListener("change", () => {
        if (![...input.files].length) return;
        if (phase === "quoted" && tokenInput.value) {
          reprice();
        } else if (phase === "checking" || phase === "reprice") {
          repricePending = true;
        }
      });
    }

    form.addEventListener("submit", (event) => {
      const total = Number(quote?.total || 0);
      if (
        sending ||
        phase === "checking" ||
        phase === "reprice" ||
        (phase === "quoted" && showCredits && total > 0 && !quote?.affordable)
      ) {
        event.preventDefault();
        return;
      }
      if (phase === "quoted" && tokenInput.value) {
        sending = true;
        confirmInput.value = "1";
        // The quoted files are already held by the server; keep them out of this submission.
        input.disabled = true;
        window.setTimeout(() => {
          sending = false;
          input.disabled = false;
        }, 0);
      }
    });

    form._documentUploadPageshow = (event) => {
      if (!event.persisted || !form.isConnected) return;
      reset();
      const files = [...input.files];
      if (files.length) uploadFiles(files);
    };

    // A form restored from a failed submission may have been left with a quote from before the
    // page was rendered; start clean.
    clearQuote();
  }
  };

  // Live refreshes replace the hidden Settings view, so the new form is bound when it appears.
  window.initDocumentUploads = initDocumentUploads;
  window.addEventListener("pageshow", (event) => {
    if (!event.persisted) return;
    for (const form of document.querySelectorAll("form[data-document-upload]")) {
      if (typeof form._documentUploadPageshow === "function") {
        form._documentUploadPageshow(event);
      }
    }
  });
  initDocumentUploads(document);
})();
