// CH+ and CH− in full screen: hold and slide to scroll.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// --- CH+ / CH− held = scroll while sliding (the full-screen view sends them as keys)
let shiftHeld = null;
function chKey(e, down) {
  if (e.key !== "ChannelUp" && e.key !== "ChannelDown") return false;
  const now = performance.now();
  if (down) {
    if (!shiftHeld) {
      shiftHeld = { key: e.key, t0: now, used: false };
      pad.classList.add("shift");
    }
    shiftHeld.last = now;
  } else if (shiftHeld) {
    if (!shiftHeld.used && now - shiftHeld.t0 < 400) scrollBy(e.key === "ChannelUp" ? 3 * NOTCH : -3 * NOTCH);
    shiftHeld = null;
    pad.classList.remove("shift");
  }
  e.preventDefault();
  return true;
}
setInterval(() => {
  if (shiftHeld && performance.now() - shiftHeld.last > 700) {
    shiftHeld = null;
    pad.classList.remove("shift");
  }
}, 200);
