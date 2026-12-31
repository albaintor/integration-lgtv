// What the pad draws: glow, trail, ripples, arrows, the scroll ring and the label.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// --- visuals: a soft glow under the finger, a fading trail, tap ripples, swipe arrows and the scroll ring
const fx = { trail: [], ripples: [], arrows: [], finger: null, ring: 0, ringFlash: 0, running: false };
function sizeCanvas() {
  const r = pad.getBoundingClientRect(),
    d = devicePixelRatio || 1;
  cv.width = Math.round(r.width * d);
  cv.height = Math.round(r.height * d);
  cx2.setTransform(d, 0, 0, d, 0, 0);
}
addEventListener("resize", () => {
  sizeCanvas();
  if (mode === "circle" && !fx.running) drawIdleRing();
});
sizeCanvas();
const local = (x, y) => {
  const r = pad.getBoundingClientRect();
  return { x: x - r.left, y: y - r.top };
};
function kick() {
  if (!fx.running) {
    fx.running = true;
    requestAnimationFrame(draw);
  }
}
// The finger's trail in the themes, drawn from the points it passed alone: nothing to keep, nothing moves once it is gone.
const CELL = 12;
const TRAILS = {
  terminal(pts, now, life) {
    // blocks on a grid that go out in steps
    const cells = new Map();
    for (let i = 0; i < pts.length; i++) {
      const b = pts[i],
        a = i && !b.first ? pts[i - 1] : b,
        n = Math.min(40, Math.max(1, Math.ceil(Math.hypot(b.x - a.x, b.y - a.y) / CELL)));
      for (let j = 1; j <= n; j++)
        cells.set(Math.floor((a.x + ((b.x - a.x) * j) / n) / CELL) + "," + Math.floor((a.y + ((b.y - a.y) * j) / n) / CELL), b.t);
    }
    for (const [k, t] of cells) {
      const [x, y] = k.split(",");
      cx2.fillStyle = "rgba(" + ACC + "," + (Math.ceil((1 - (now - t) / life) * 4) / 4) * 0.6 + ")";
      cx2.fillRect(x * CELL, y * CELL, CELL - 2, CELL - 2);
    }
  },
  fire(pts, now, life) {
    // sparks that rise, shrink and cool down
    cx2.lineCap = "round";
    for (let i = 1; i < pts.length; i++) {
      const a = pts[i - 1],
        b = pts[i];
      if (b.first) continue;
      const n = Math.min(6, Math.max(1, Math.round(Math.hypot(b.x - a.x, b.y - a.y) / 9)));
      for (let j = 1; j <= n; j++) {
        const r = Math.abs(Math.sin((b.t % 1000) * 12.9898 + j * 78.233) * 43758.5453) % 1,
          k = (now - b.t) / life,
          r2 = (r * 7.31) % 1; // the same for a spark in every frame
        const x = a.x + ((b.x - a.x) * j) / n + (r - 0.5) * (8 + 34 * k),
          y = a.y + ((b.y - a.y) * j) / n - (14 + 46 * r2) * k * k + (r2 - 0.5) * 8;
        cx2.fillStyle =
          "rgba(255," + Math.round(215 - 150 * k) + "," + Math.round(120 * (1 - k) * (1 - k)) + "," + (0.95 * (1 - k)).toFixed(2) + ")";
        cx2.beginPath();
        cx2.arc(x, y, (1.2 + 3 * r) * (1 - k * 0.8), 0, Math.PI * 2);
        cx2.fill();
      }
    }
  },
  miami(pts, now, life) {
    // two neon tubes, side by side
    cx2.lineCap = cx2.lineJoin = "round";
    for (const [off, col] of [
      [-5, "255,79,176"],
      [5, "70,230,255"],
    ])
      for (const [w, al] of [
        [9, 0.22],
        [2.5, 0.95],
      ])
        for (let i = 1; i < pts.length; i++) {
          const a = pts[i - 1],
            b = pts[i],
            k = 1 - (now - b.t) / life;
          if (b.first) continue;
          cx2.strokeStyle = "rgba(" + col + "," + (al * k).toFixed(2) + ")";
          cx2.lineWidth = w;
          cx2.beginPath();
          cx2.moveTo(a.x + off, a.y + off);
          cx2.lineTo(b.x + off, b.y + off);
          cx2.stroke();
        }
  },
};
function draw(t) {
  const w = cv.width / (devicePixelRatio || 1),
    h = cv.height / (devicePixelRatio || 1);
  cx2.clearRect(0, 0, w, h);
  let busy = false;
  if (mode === "circle") {
    // the wheel
    const R = Math.min(w, h) * 0.3,
      mx = w / 2,
      my = h / 2;
    cx2.lineWidth = 2;
    cx2.strokeStyle = "rgba(" + ACC + "," + (0.18 + fx.ringFlash * 0.5) + ")";
    cx2.beginPath();
    cx2.arc(mx, my, R, 0, Math.PI * 2);
    cx2.stroke();
    if (fx.finger) {
      const a = fx.ring;
      cx2.fillStyle = "rgba(" + ACC + ",0.9)";
      cx2.beginPath();
      cx2.arc(mx + Math.cos(a) * R, my + Math.sin(a) * R, 5, 0, Math.PI * 2);
      cx2.fill();
    }
    if (fx.ringFlash > 0.01) {
      fx.ringFlash *= 0.85;
      busy = true;
    }
  }
  // trail
  const now = performance.now();
  if (opts.effects === "off") fx.trail = fx.ripples = fx.arrows = [];
  const look = document.body.classList.contains("offline") ? "classic" : document.documentElement.dataset.theme,
    LIFE = { fire: 560, terminal: 420, miami: 340 }[look] || 260;
  fx.trail = fx.trail.filter((p) => now - p.t < LIFE);
  if (TRAILS[look]) {
    if (fx.trail.length) {
      TRAILS[look](fx.trail, now, LIFE);
      busy = true;
    }
  } else if (fx.trail.length > 1) {
    cx2.lineCap = "round";
    cx2.lineJoin = "round";
    for (let i = 1; i < fx.trail.length; i++) {
      const a = fx.trail[i - 1],
        b = fx.trail[i],
        k = 1 - (now - b.t) / 260;
      if (b.first) continue;
      cx2.strokeStyle = "rgba(" + ACC + "," + 0.45 * k + ")";
      cx2.lineWidth = 2 + 6 * k;
      cx2.beginPath();
      cx2.moveTo(a.x, a.y);
      cx2.lineTo(b.x, b.y);
      cx2.stroke();
    }
    busy = true;
  }
  // finger glow
  if (fx.finger) busy = true;
  if (fx.finger && opts.effects !== "off" && look === "terminal") {
    // a block cursor
    const q = (v) => Math.floor(v / CELL) * CELL;
    cx2.fillStyle = "rgba(" + ACC + ",.9)";
    cx2.fillRect(q(fx.finger.x) - CELL, q(fx.finger.y) - CELL, CELL * 2 - 2, CELL * 2 - 2);
  } else if (fx.finger && opts.effects !== "off") {
    const f = fx.finger,
      gr = cx2.createRadialGradient(f.x, f.y, 0, f.x, f.y, 46);
    gr.addColorStop(0, shiftHeld ? "rgba(229,168,59,0.35)" : "rgba(" + ACC + ",0.30)");
    gr.addColorStop(1, "rgba(" + ACC + ",0)");
    cx2.fillStyle = gr;
    cx2.beginPath();
    cx2.arc(f.x, f.y, 46, 0, Math.PI * 2);
    cx2.fill();
    busy = true;
  }
  // ripples
  fx.ripples = fx.ripples.filter((r) => now - r.t < 380);
  for (const r of fx.ripples) {
    const k = (now - r.t) / 380;
    cx2.strokeStyle = (r.c || "rgba(" + ACC + ",") + 0.6 * (1 - k) + ")";
    cx2.lineWidth = 2;
    busy = true;
    if (look === "terminal") {
      const q = 8 + 34 * k;
      cx2.strokeRect(r.x - q, r.y - q, 2 * q, 2 * q);
      continue;
    }
    cx2.beginPath();
    cx2.arc(r.x, r.y, 8 + 34 * k, 0, Math.PI * 2);
    cx2.stroke();
  }
  // swipe arrows: a chevron that slides out from the middle
  fx.arrows = fx.arrows.filter((a) => now - a.t < 320);
  for (const a of fx.arrows) {
    const k = (now - a.t) / 320,
      mx = w / 2 + a.dx * 40 * k,
      my = h / 2 + a.dy * 40 * k,
      s = 22;
    cx2.strokeStyle = "rgba(216,220,230," + 0.8 * (1 - k) + ")";
    cx2.lineWidth = 4;
    cx2.lineCap = "round";
    cx2.save();
    cx2.translate(mx, my);
    cx2.rotate(Math.atan2(a.dy, a.dx));
    cx2.beginPath();
    cx2.moveTo(-s / 2, -s);
    cx2.lineTo(s / 2, 0);
    cx2.lineTo(-s / 2, s);
    cx2.stroke();
    cx2.restore();
    busy = true;
  }
  if (busy || (mode === "circle" && fx.finger)) requestAnimationFrame(draw);
  else {
    fx.running = false;
    cx2.clearRect(0, 0, w, h);
    if (mode === "circle") drawIdleRing();
  }
}
function drawIdleRing() {
  const w = cv.width / (devicePixelRatio || 1),
    h = cv.height / (devicePixelRatio || 1),
    R = Math.min(w, h) * 0.3;
  cx2.clearRect(0, 0, w, h);
  cx2.lineWidth = 2;
  cx2.strokeStyle = "rgba(" + ACC + ",0.18)";
  cx2.beginPath();
  cx2.arc(w / 2, h / 2, R, 0, Math.PI * 2);
  cx2.stroke();
}
const ripple = (x, y, c) => {
  const p = local(x, y);
  fx.ripples.push({ x: p.x, y: p.y, t: performance.now(), c });
  kick();
};
const arrow = (dir) => {
  const d = { UP: [0, -1], DOWN: [0, 1], LEFT: [-1, 0], RIGHT: [1, 0] }[dir];
  fx.arrows.push({ dx: d[0], dy: d[1], t: performance.now() });
  kick();
};

// --- the label: what a button did, or what is wrong
let cueT = null;
function cue(text, cls, ms) {
  clearTimeout(cueT);
  $("cue").textContent = text;
  $("cue").className = cls || "";
  if (ms) cueT = setTimeout(() => cue(""), ms);
}

// --- keep the remote's screen on while the trackpad is in use (if the web view allows it)
let wake = null,
  wakeIdle = null;
function keepAwake() {
  clearTimeout(wakeIdle);
  wakeIdle = setTimeout(() => {
    if (wake) {
      wake.release().catch(() => {});
      wake = null;
    }
  }, 90000);
  if (wake || !navigator.wakeLock) return;
  navigator.wakeLock
    .request("screen")
    .then((w) => {
      wake = w;
      w.addEventListener("release", () => {
        wake = null;
      });
    })
    .catch(() => {});
}
