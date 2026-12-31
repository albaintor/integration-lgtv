// The sideways keyboard, for the text fields of the TV.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// Drawn by the page, for a remote turned on its side: wide keys, and it knows where the finger landed. What it types goes straight
// into the text field that has the focus on the TV. The line at the top shows what was typed here, not what the field holds.
const side = (() => {
  const box = $("side"),
    H = 480,
    BAR = 56,
    GAP = 5,
    ICON = {
      back: '<path d="M9 5h11a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H9l-6-7z"/><path d="M12 9.5l5 5M17 9.5l-5 5"/>',
      enter: '<path d="M20 5v7a2 2 0 0 1-2 2H5"/><path d="M9 10l-4 4 4 4"/>',
    };
  const ROWS = {
    de: ["qwertzuiop\u00fc", "asdfghjkl\u00f6\u00e4", "yxcvbnm\u00df"],
    ch: ["qwertzuiop\u00fc", "asdfghjkl\u00f6\u00e4", "yxcvbnm\u00e9\u00e0\u00e8"],
    fr: ["azertyuiop", "qsdfghjklm", "wxcvbn\u00e9\u00e8\u00e0\u00e7\u00f9"],
    es: ["qwertyuiop", "asdfghjkl\u00f1", "zxcvbnm"],
    it: ["qwertyuiop\u00e8", "asdfghjkl\u00f2\u00e0", "zxcvbnm\u00f9\u00ec"],
    se: ["qwertyuiop\u00e5", "asdfghjkl\u00f6\u00e4", "zxcvbnm"],
    no: ["qwertyuiop\u00e5", "asdfghjkl\u00f8\u00e6", "zxcvbnm"],
    dk: ["qwertyuiop\u00e5", "asdfghjkl\u00e6\u00f8", "zxcvbnm"],
  };
  const NAMES = {
    us: "QWERTY",
    de: "German",
    ch: "Swiss",
    fr: "French",
    es: "Spanish",
    it: "Italian",
    se: "Swedish",
    no: "Norwegian",
    dk: "Danish",
  };
  const SYMS = ["@#&_-+=/\\|", "!?:;'\"()[]", "%*~<>{}$\u20ac\u00a3"];
  let W = 800,
    keys = [],
    sym = false,
    shift = 0, // 1 = for the next letter, 2 = until it is tapped again
    shiftAt = 0,
    flipped = false,
    txt = null,
    said = "", // typed here
    trouble = "",
    nowhere = false,
    secret = false,
    rep = null,
    last = null,
    leaving = false,
    fresh = false, // it came up by itself and wasn't used yet
    count = 0;
  // a key: [label, width, what it does, class]
  const chr = (c) => [c, 1, { c }],
    K = (label, w, does) => [label, w, does, "s"];
  function rows() {
    const [a, b, c] = ROWS[opts.letters] || ["qwertyuiop", "asdfghjkl", "zxcvbnm"],
      digits = [..."1234567890"].map(chr).concat([K("back", 1.5, { back: 1 })]),
      foot = [
        K(sym ? "abc" : "&123", 1.4, { sym: 1 }),
        chr("@"),
        K("space", 4, { c: " " }),
        chr("."),
        K(".com", 1.3, { c: ".com" }),
        K("enter", 1.6, { enter: 1 }),
      ];
    if (sym) return [digits, ...SYMS.map((r) => [...r].map(chr)), foot];
    return [digits, [...a].map(chr), [...b].map(chr), [K("Shift", 1.5, { shift: 1 }), ...[...c].map(chr), chr("-")], foot];
  }
  function add(label, x, y, w, h, does, cls) {
    const d = document.createElement("div");
    d.className = cls || "";
    d.style.cssText = `left:${x}px;top:${y}px;width:${w}px;height:${h}px`;
    if (ICON[label])
      d.innerHTML = `<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${ICON[label]}</svg>`;
    else d.textContent = label;
    box.append(d);
    const k = { x, y, w, h, does, el: d };
    if (does) keys.push(k);
    return k;
  }
  function build() {
    if (box.hidden) return;
    const T = innerHeight,
      S = innerWidth;
    W = Math.max(560, Math.min(800, Math.round((T * H) / S)));
    box.classList.toggle("slim", W < 700);
    const zoom = Math.min(T / W, S / H);
    flipped = opts.kbflip === "yes";
    box.style.width = W + "px";
    box.style.height = H + "px";
    box.style.transform = flipped
      ? `translate(${(S - H * zoom) / 2}px, ${T - (T - W * zoom) / 2}px) rotate(-90deg) scale(${zoom})`
      : `translate(${S - (S - H * zoom) / 2}px, ${(T - W * zoom) / 2}px) rotate(90deg) scale(${zoom})`;
    box.replaceChildren();
    keys = [];
    txt = add("", GAP, GAP, W - 156, BAR - GAP, null, "txt").el;
    add("Turn", W - 146, GAP, 68, BAR - GAP, { flip: 1 }, "s");
    add("Close", W - 73, GAP, 68, BAR - GAP, { close: 1 }, "s");
    const all = rows(),
      h = (H - BAR - GAP) / all.length;
    all.forEach((r, i) => {
      const sum = r.reduce((n, k) => n + k[1], 0),
        u = Math.min(110, (W - GAP) / sum);
      let x = GAP / 2 + (W - GAP - u * sum) / 2;
      for (const [label, w, does, cls] of r) {
        add(label, x + GAP / 2, BAR + GAP / 2 + i * h + GAP / 2, w * u - GAP, h - GAP, does, cls);
        x += w * u;
      }
    });
    paint();
    show();
  }
  // \u00df has no capital of one letter
  const up = (c) => (c.toUpperCase().length === 1 ? c.toUpperCase() : c);
  function paint() {
    for (const k of keys) {
      const d = k.does;
      if (d.c && d.c.length === 1 && d.c !== " " && !sym) k.el.textContent = shift ? up(d.c) : d.c;
      if (d.shift) {
        k.el.classList.toggle("on", shift === 1);
        k.el.classList.toggle("lock", shift === 2);
      }
    }
  }
  function show() {
    if (box.hidden || !txt) return;
    const off = document.body.classList.contains("offline");
    const why = trouble || (nowhere ? "No text field on the TV. In this app, use the arrows" : "");
    txt.classList.toggle("off", off || !!why);
    txt.classList.toggle("empty", !said || off || !!why);
    txt.textContent = off
      ? stxt.textContent
      : why || (said ? (secret ? "\u2022".repeat(Math.min(40, said.length)) : said.slice(-60)) + "|" : "Typing on the TV\u2026");
  }
  function local2(e) {
    const r = box.getBoundingClientRect(),
      z = r.height / W;
    return flipped ? [(r.bottom - e.clientY) / z, (e.clientX - r.left) / z] : [(e.clientY - r.top) / z, (r.right - e.clientX) / z];
  }
  const dist = (k, x, y) => Math.hypot(Math.max(k.x - x, 0, x - k.x - k.w), Math.max(k.y - y, 0, y - k.y - k.h));
  function keyAt(x, y) {
    let best = null,
      d = 40;
    for (const k of keys) {
      const q = dist(k, x, y);
      if (q < d) {
        d = q;
        best = k;
      }
    }
    return best;
  }
  function run(k) {
    const d = k.does;
    if (d.c || d.back || d.enter) {
      trouble = "";
      count++;
    }
    if (d.c) {
      const s = shift && !sym && d.c.length === 1 ? up(d.c) : d.c;
      send({ t: "type", s });
      said += s;
      if (shift === 1) shift = 0;
      paint();
    } else if (d.back) {
      send({ t: "del", n: 1 });
      said = Array.from(said).slice(0, -1).join("");
    } else if (d.enter) {
      send({ t: "enter" });
      said = "";
    } else if (d.shift) {
      const now = performance.now();
      shift = shift === 2 ? 0 : shift === 1 ? (now - shiftAt < 450 ? 2 : 0) : 1;
      shiftAt = now;
      paint();
    } else if (d.sym) {
      sym = !sym;
      build();
    } else if (d.flip) set("kbflip", flipped ? "no" : "yes");
    else if (d.close) leaving = true; // when the finger is off, so it doesn't reach what lies under
    show();
  }
  function down(e) {
    const [x, y] = local2(e),
      k = keyAt(x, y);
    lift();
    fresh = false;
    last = { x, y, t: performance.now() };
    if (!k) return;
    k.el.classList.add("hit");
    setTimeout(() => k.el.classList.remove("hit"), 110);
    keepAwake();
    run(k);
    let n = 0; // should the finger's release get lost, it ends by itself
    if (k.does.back)
      rep = setTimeout(function again() {
        if (box.hidden || document.hidden || ++n > 100) return;
        run(k);
        rep = setTimeout(again, 90);
      }, 450);
  }
  const lift = () => clearTimeout(rep);
  box.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    down(e);
  });
  // The screen reports one finger. When the next thumb lands before the last one has left, that finger seems to jump: a new key.
  box.addEventListener("pointermove", (e) => {
    if (!last) return;
    const [x, y] = local2(e),
      now = performance.now();
    if (Math.hypot(x - last.x, y - last.y) > 95 && now - last.t < 120) down(e);
    else last = { x, y, t: now };
  });
  for (const n of ["pointerup", "pointercancel"])
    box.addEventListener(n, () => {
      lift();
      last = null;
      if (leaving) close("Close");
    });
  function open(via, byItself) {
    if (!box.hidden) return;
    fresh = byItself === true;
    said = trouble = "";
    sym = leaving = false;
    shift = count = 0;
    box.hidden = false;
    build();
    plog("keyboard open via " + via);
  }
  function close(via) {
    leaving = fresh = false;
    if (box.hidden) return;
    lift();
    last = null;
    box.hidden = true;
    plog(`keyboard closed: ${via}, ${count} keys`);
  }
  // the d-pad turns with the remote
  const TURN = { UP: "LEFT", LEFT: "DOWN", DOWN: "RIGHT", RIGHT: "UP" },
    BACKTURN = { LEFT: "UP", DOWN: "LEFT", RIGHT: "DOWN", UP: "RIGHT" };
  const order = Object.keys(NAMES);
  return {
    build,
    show,
    open,
    close,
    isOpen: () => !box.hidden,
    // came up by itself, and nobody typed: the text field is gone, so is the keyboard
    unasked: () => fresh && close("no text field any more"),
    refused: () => {
      trouble = "The TV didn't take that: select a text field first";
      show();
    },
    // none: the TV has no text field, as far as it says
    field: (hidden, none) => {
      secret = hidden;
      nowhere = none;
      show();
    },
    dpad: (n) => (box.hidden ? n : (flipped ? BACKTURN : TURN)[n] || n),
    lettersName: () => NAMES[opts.letters] || NAMES.us,
    nextLetters: () => order[(order.indexOf(opts.letters) + 1) % order.length],
  };
})();
addEventListener("resize", side.build);
// The TV says when a text field gets or loses the focus: the Type button glows, and if wanted the keyboard opens by itself.
let hadField = false;
function textField({ on, hidden, known }) {
  document.body.classList.toggle("text", on);
  side.field(hidden, known && !on);
  if (on && !hadField && opts.kbpop === "on") side.open("a text field on the TV", true);
  if (!on) side.unasked();
  hadField = on;
}
