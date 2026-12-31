// Movement and scrolling on their way to the integration.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// Movement is accumulated and flushed once per frame. A frame is
// only asked for when something moved, so an idle page does no work.
let flushing = false;
const moved = () => {
  if (!flushing) {
    flushing = true;
    requestAnimationFrame(flush);
  }
};
// Whole steps only, the rest waits. The tiny extra makes up for sums that end at 2.9999999.
const whole = (v) => Math.trunc(v + Math.sign(v) * 1e-6);
function flush() {
  flushing = false;
  const dx = whole(accX),
    dy = whole(accY),
    ds = whole(accS);
  if (dx || dy) {
    send({ t: "m", dx, dy });
    accX -= dx;
    accY -= dy;
  }
  if (ds) {
    send({ t: "s", dy: ds });
    accS -= ds;
  }
}
// Scrolling with a finger, and the glide after it (off unless chosen): it starts at the speed of the last moments, slows down,
// and ends at once with the next touch or key.
const tallyS = { n: 0, glides: 0, stopped: 0, long: 0, t: null };
function logScroll() {
  const c = tallyS;
  if (!c.n) return;
  send({
    t: "log",
    s:
      `scrolling: ${c.n} strokes, ${c.glides} glides` +
      (c.glides ? `, longest ${Math.round(c.long)} ms, ${c.stopped} stopped by a touch or key` : ""),
  });
  c.n = c.glides = c.stopped = c.long = 0;
}
const glide = { on: false, trace: [], v: 0, t: 0, raf: 0, stopped: -1e9 };
// as fast, and in the direction, that the settings say
const asSet = (px) => px * SCROLLS[opts.scrollspeed] * (opts.scroll === "reversed" ? -1 : 1);
function scrollBy(px) {
  accS += asSet(px);
  moved();
}
function scrollPx(d) {
  d = asSet(d * SCROLL);
  accS += d;
  glide.trace.push([performance.now(), d]);
  if (glide.trace.length > 40) glide.trace.shift();
  moved();
}
function glideOff() {
  if (glide.raf) {
    cancelAnimationFrame(glide.raf);
    glide.raf = 0;
    accS = 0;
    glide.stopped = performance.now();
    tallyS.stopped++;
    tallyS.long = Math.max(tallyS.long, glide.stopped - glide.t0);
  }
  glide.trace = [];
}
function glideOn() {
  const now = performance.now(),
    last = glide.trace.filter((p) => now - p[0] < 100);
  glide.trace = [];
  tallyS.n++;
  clearTimeout(tallyS.t);
  tallyS.t = setTimeout(logScroll, 5000);
  if (!glide.on || last.length < 3) return;
  glide.v = last.reduce((n, p) => n + p[1], 0) / Math.max(16, now - last[0][0]);
  glide.v = Math.max(-3, Math.min(3, glide.v)); // px per ms
  if (Math.abs(glide.v) < 0.25) return;
  glide.t = glide.t0 = now;
  tallyS.glides++;
  glide.raf = requestAnimationFrame(function step() {
    const t = performance.now(),
      dt = Math.min(50, t - glide.t);
    glide.t = t;
    if (document.hidden || document.body.classList.contains("offline") || Math.abs(glide.v) < 0.02) {
      glide.raf = 0;
      tallyS.long = Math.max(tallyS.long, t - glide.t0);
      return;
    }
    accS += glide.v * dt;
    glide.v *= Math.exp(-dt / 330);
    flush();
    glide.raf = requestAnimationFrame(step);
  });
}
addEventListener("pointerdown", glideOff, true);
addEventListener(
  "keydown",
  (e) => {
    if (!shiftHeld || e.key !== shiftHeld.key) glideOff();
  },
  true,
);

// The scroll strip.
function track(el, onMove, onEnd) {
  let id = null,
    lx = 0,
    ly = 0;
  el.addEventListener("pointerdown", (e) => {
    if (id !== null) return;
    id = e.pointerId;
    lx = e.clientX;
    ly = e.clientY;
    el.setPointerCapture(id);
    el.classList.add("active");
    keepAwake();
    e.preventDefault();
  });
  el.addEventListener("pointermove", (e) => {
    if (e.pointerId !== id) return;
    const dx = e.clientX - lx,
      dy = e.clientY - ly;
    lx = e.clientX;
    ly = e.clientY;
    if (Math.hypot(dx, dy) > 90) return; // same jump guard as the pad
    onMove(dx, dy);
    e.preventDefault();
  });
  const end = (e) => {
    if (e.pointerId !== id) return;
    if (e.type === "pointerup") onEnd();
    id = null;
    el.classList.remove("active");
  };
  el.addEventListener("pointerup", end);
  el.addEventListener("pointercancel", end);
}
