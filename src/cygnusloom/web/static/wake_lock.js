(() => {
  // An open campaign keeps the screen awake. A turn can take minutes, and a phone or desktop
  // that dims or locks during one loses the reader's place. The Screen Wake Lock API is only
  // offered in secure contexts. The browser drops the lock whenever the page is hidden, so ask
  // for a new one whenever the campaign comes back instead of holding a stale sentinel.
  const wakeLock = navigator.wakeLock;
  if (!wakeLock || typeof wakeLock.request !== "function") return;

  let sentinel = null;
  let pending = null;

  const drop = () => {
    const held = sentinel;
    sentinel = null;
    held?.release().catch(() => {});
  };

  const acquire = () => {
    if (pending || sentinel || document.visibilityState !== "visible") return;
    pending = wakeLock.request("screen").then(
      (held) => {
        pending = null;
        if (document.visibilityState !== "visible") {
          held.release().catch(() => {});
          return;
        }
        sentinel = held;
        held.addEventListener("release", () => {
          if (sentinel === held) sentinel = null;
        });
      },
      () => {
        // Battery saver, a permissions policy, or an unsupported platform: play carries on
        // exactly as it did before.
        pending = null;
      },
    );
  };

  acquire();
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") acquire();
    else drop();
  });
  window.addEventListener("pageshow", acquire);
  window.addEventListener("pagehide", drop);
})();
