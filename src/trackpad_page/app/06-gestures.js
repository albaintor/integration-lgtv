// The gesture engine: what a finger on the pad means.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// g is the touch in progress, or null.
let g = null,
  lastTapAt = 0,
  tapTimer = null;
const AMBER = "rgba(229,168,59,",
  RED = "rgba(229,83,59,"; // the ripples' colours, without how strong
const turn = (a) => {
  while (a > Math.PI) a -= 2 * Math.PI;
  while (a < -Math.PI) a += 2 * Math.PI;
  return a;
};

// --- a finger lands
// travel = distance covered, far = furthest from where it landed, mx/my = pointer movement of this touch, wx/wy = movement that
// waits to see whether this is only a tap, speed = of the finger, px per ms, smoothed
const newTouch = (e, now) => ({
  id: e.pointerId,
  x: e.clientX,
  y: e.clientY,
  x0: e.clientX,
  y0: e.clientY,
  t0: now,
  events: 0,
  travel: 0,
  far: 0,
  mx: 0,
  my: 0,
  wx: 0,
  wy: 0,
  speed: null,
  movedAt: now,
  held: false,
  dir: null, // dir, turned, vx, vy: which way it goes, for Circle
  turned: 0,
  vx: 0,
  vy: 0,
  swipe: null,
  lastMove: now,
  stopper: now - glide.stopped < 60, // this touch ended a glide: it isn't a click as well
});
pad.addEventListener("pointerdown", (e) => {
  if (g) return;
  e.preventDefault();
  try {
    pad.setPointerCapture(e.pointerId);
  } catch (_) {}
  more.hide();
  keepAwake();
  g = newTouch(e, performance.now());
  pad.classList.add("active");
  fx.finger = local(e.clientX, e.clientY);
  kick();
  g.holdT = setTimeout(held, HOLD_MS);
});
// In Swipe, a finger that rests is Menu. It never rests quite still, so what counts is how far it got, not how much it trembled.
function held() {
  if (!g || g.far >= HOLD_PX || shiftHeld || mode !== "swipe") return;
  g.held = true;
  key("MENU");
  ripple(g.x, g.y, AMBER);
}

// --- it moves
pad.addEventListener("pointermove", (e) => {
  if (!g || e.pointerId !== g.id) return;
  e.preventDefault();
  const dx = e.clientX - g.x,
    dy = e.clientY - g.y,
    now = performance.now();
  g.x = e.clientX;
  g.y = e.clientY;
  if (jumped(dx, dy)) {
    send({ t: "jump", dx: Math.round(dx), dy: Math.round(dy), ev: g.events });
    return;
  }
  follow(dx, dy, now);
  if (shiftHeld) {
    shiftHeld.used = true;
    scrollPx(-dy);
  } else if (mode === "pointer") movePointer(dx, dy, now);
  else if (mode === "circle") moveCircle(dx, dy);
  else if (mode === "swipe") moveSwipe(dx, dy, now);
});
// Jump guard: a real finger can't travel this far between two events (50 per second). The remote sometimes reports one bogus
// position, such as back where the touch started: that isn't movement.
function jumped(dx, dy) {
  const step = Math.hypot(dx, dy),
    backToStart = Math.hypot(g.x - g.x0, g.y - g.y0) < 12 && step > 30 && g.travel > 40;
  return step > JUMP_PX || backToStart;
}
// Keeps count of how far the finger went, and draws the trail.
function follow(dx, dy, now) {
  g.events++;
  g.travel += Math.abs(dx) + Math.abs(dy);
  g.far = Math.max(g.far, Math.hypot(g.x - g.x0, g.y - g.y0));
  const p = local(g.x, g.y);
  fx.finger = p;
  fx.trail.push({ x: p.x, y: p.y, t: now });
  kick();
}
// How much of the normal distance a finger at this speed moves the pointer.
function careful(step, now) {
  const v = step / Math.max(4, now - g.movedAt),
    slowest = AIM[opts.aim] || 1;
  g.speed = g.speed === null ? v : g.speed * 0.6 + v * 0.4;
  g.movedAt = now;
  const part = (g.speed - CRAWL) / (STROLL - CRAWL);
  return slowest + (1 - slowest) * Math.max(0, Math.min(1, part));
}
function movePointer(dx, dy, now) {
  const step = Math.hypot(dx, dy),
    f = SENS * (SPEEDS[opts.speed] || 1) * (1 + Math.min(step, 40) * ACCEL) * careful(step, now);
  g.wx += dx * f;
  g.wy += dy * f;
  if (now - g.t0 < LAND_MS && g.far < LAND_PX) return;
  accX += g.wx;
  accY += g.wy;
  g.mx += g.wx;
  g.my += g.wy;
  g.wx = g.wy = 0;
  moved();
}
// Circle: every seventh of half a turn is one notch, sent as it goes and not notch by notch.
// A finger wobbles, and the TV would show it. So the direction is that of the last ROUND_PX or so, and it has to change by more
// than SLACK before the page comes along.
function moveCircle(dx, dy) {
  const STEP = Math.PI / 7,
    ROUND_PX = 12,
    SLACK = 0.2,
    keep = Math.exp(-Math.hypot(dx, dy) / ROUND_PX);
  g.vx = g.vx * keep + dx;
  g.vy = g.vy * keep + dy;
  if (Math.hypot(g.vx, g.vy) < 4) return;
  const dir = Math.atan2(g.vy, g.vx),
    change = g.dir === null ? 0 : turn(dir - g.dir);
  g.dir = dir;
  if (Math.abs(change) > 2) return; // the finger went back the way it came, which isn't a turn
  g.turned += change;
  const by = g.turned - Math.max(-SLACK, Math.min(SLACK, g.turned));
  if (!by) return;
  g.turned -= by;
  scrollBy((-by / STEP) * NOTCH); // clockwise = down
  fx.ring += by;
  fx.ringFlash = 1;
}
// Swipe: an arrow button once the direction is clear, and another for every 60 px further that way.
function moveSwipe(dx, dy, now) {
  if (!g.swipe) {
    const tx = g.x - g.x0,
      ty = g.y - g.y0;
    if (Math.hypot(tx, ty) <= 40) return;
    g.swipe = Math.abs(tx) > Math.abs(ty) ? (tx > 0 ? "RIGHT" : "LEFT") : ty > 0 ? "DOWN" : "UP";
    swipeOn();
    g.lastMove = now;
    return;
  }
  const along = { RIGHT: g.x - g.sx, LEFT: g.sx - g.x, DOWN: g.y - g.sy, UP: g.sy - g.y }[g.swipe];
  if (along > 60) swipeOn();
  if (Math.abs(dx) + Math.abs(dy) > 1) g.lastMove = now;
}
function swipeOn() {
  key(g.swipe);
  arrow(g.swipe);
  g.sx = g.x;
  g.sy = g.y;
}
// swipe and hold: keep repeating the arrow while the finger rests at the end of a swipe
setInterval(() => {
  if (!g || mode !== "swipe" || !g.swipe || shiftHeld) return;
  if (performance.now() - g.lastMove > 400) {
    key(g.swipe);
    arrow(g.swipe);
  }
}, 150);

// --- it lifts
function end(e) {
  if (!g || e.pointerId !== g.id) return;
  clearTimeout(g.holdT);
  if (shiftHeld && shiftHeld.used && e.type === "pointerup") glideOn();
  const tap = e.type === "pointerup" && !g.stopper && !g.held && performance.now() - g.t0 < TAP_MS && g.far < TAP_PX && !shiftHeld;
  if (tap && mode === "pointer") tapPointer();
  else if (tap && mode === "swipe") tapSwipe(g.x, g.y);
  g = null;
  fx.finger = null;
  kick();
  pad.classList.remove("active");
}
pad.addEventListener("pointerup", end);
pad.addEventListener("pointercancel", end);
// A tap clicks where the pointer was when the finger landed: whatever it moved by rolling is taken back first.
function tapPointer() {
  accX -= g.mx;
  accY -= g.my;
  flush();
  send({ t: "c" });
  ripple(g.x, g.y);
  taps.n++;
  taps.roll += g.far;
  taps.most = Math.max(taps.most, g.far);
  clearTimeout(taps.timer);
  taps.timer = setTimeout(logTaps, 10000);
}
// In Swipe a tap is OK and two quick ones Back, so the first waits to see whether another follows.
function tapSwipe(x, y) {
  const now = performance.now();
  if (now - lastTapAt < 320) {
    clearTimeout(tapTimer);
    lastTapAt = 0;
    key("BACK");
    ripple(x, y, RED);
    return;
  }
  lastTapAt = now;
  tapTimer = setTimeout(() => {
    lastTapAt = 0;
    key("ENTER");
    ripple(x, y);
  }, 320);
}
// For the log: how much fingers roll while tapping.
const taps = { n: 0, roll: 0, most: 0, timer: null };
function logTaps() {
  send({
    t: "log",
    s: `taps: ${taps.n}, aim ${opts.aim}, the finger rolled ${(taps.roll / taps.n).toFixed(1)} px on average, ${Math.round(taps.most)} at most`,
  });
  taps.n = taps.roll = taps.most = 0;
}
