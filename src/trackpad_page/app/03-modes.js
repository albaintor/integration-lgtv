// Pointer, Swipe and Circle.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// Pointer: slide to move the TV's pointer, tap = click.
// Swipe:   swipe = arrow button (keep going or hold to repeat), tap = OK, double tap = Back, long press = Menu.
// Circle:  draw circles to scroll, like an iPod click wheel. Clockwise = down.
// In full screen, holding CH+ or CH− turns sliding into scrolling in every mode; a short press scrolls a step.
const HOLD_MS = 550,
  HOLD_PX = 22,
  NOTCH = 40,
  JUMP_PX = 90;
const pad = $("pad"),
  cv = $("fx"),
  cx2 = cv.getContext("2d");
const MODES = ["pointer", "swipe", "circle"];
const HINTS = {
  pointer: "Slide to move · tap to click",
  swipe: "Swipe for arrows · hold to repeat · tap = OK · double tap = Back",
  circle: "Draw circles to scroll · clockwise = down",
};
let mode = "pointer";
try {
  const m = localStorage.getItem("tv_mode");
  if (MODES.includes(m)) mode = m;
} catch (_) {}
function setMode(m) {
  mode = m;
  try {
    localStorage.setItem("tv_mode", m);
  } catch (_) {}
  document.querySelectorAll("#top button").forEach((b) => b.classList.toggle("on", b.dataset.m === m));
  $("hint").textContent = HINTS[m];
  if (m === "circle") drawIdleRing();
  else if (!fx.running) cx2.clearRect(0, 0, cv.width, cv.height);
}
const key = (n) => send({ t: "b", n });
