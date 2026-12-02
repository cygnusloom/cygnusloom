(() => {
  // A "type this to confirm" prompt names something long enough to mistype: a campaign, a
  // model id, an account address. The copy button beside the value fills the clipboard, so
  // the prompt keeps its check without the retyping.
  //
  // The clipboard API needs a secure page. A server on plain HTTP falls back to the older
  // execCommand copy, and if even that is refused the value is selected so it can be copied
  // from the keyboard. An embedded browser can leave the clipboard promise pending (it asks
  // its host window for permission and never hears back), so the write gets a short deadline
  // instead of leaving the button looking broken.
  const labels = new WeakMap();
  const timers = new WeakMap();
  const COPY_DEADLINE_MS = 500;

  const select = (node) => {
    const range = document.createRange();
    range.selectNodeContents(node);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
  };

  const legacyCopy = (text) => {
    const field = document.createElement("textarea");
    field.value = text;
    field.setAttribute("readonly", "");
    field.style.position = "fixed";
    field.style.top = "-1000px";
    document.body.append(field);
    field.select();
    try {
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      field.remove();
    }
  };

  const clipboardWrite = async (text) => {
    if (!navigator.clipboard?.writeText) return false;
    let deadline;
    try {
      await Promise.race([
        navigator.clipboard.writeText(text),
        new Promise((_, reject) => {
          deadline = setTimeout(
            () => reject(new Error("the clipboard did not answer")),
            COPY_DEADLINE_MS,
          );
        }),
      ]);
      return true;
    } catch {
      return false;
    } finally {
      clearTimeout(deadline);
    }
  };

  const say = (button, text) => {
    if (!labels.has(button)) labels.set(button, button.textContent);
    button.textContent = text;
    button.dataset.copyState = text.toLowerCase();
    clearTimeout(timers.get(button));
    timers.set(
      button,
      setTimeout(() => {
        button.textContent = labels.get(button);
        delete button.dataset.copyState;
      }, 1600),
    );
  };

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-copy]");
    if (!button) return;
    const text = button.dataset.copy || "";
    const copied = (await clipboardWrite(text)) || legacyCopy(text);
    if (copied) {
      say(button, "Copied");
      return;
    }
    const value = button.closest(".confirm-value")?.querySelector("strong");
    if (value) select(value);
    say(button, "Selected");
  });
})();
