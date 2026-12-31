// The buttons under the pad with more behind each of them, the scroll strip, and the remote's own buttons.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// Each button does one thing with a tap and has related ones behind it. Hold it, or press and slide: they appear above it. Slide on
// to one and let go, all in one go; or let go at once and tap one. Tapping the same thing again (Volume +) keeps them open.
const more = (() => {
  const box = $("more"),
    HOLD = 320,
    SLIDE = 26;
  let from = null,
    byTouch = false,
    timer = null,
    hit = null,
    list = [];
  const K = (name, n, o) => ({ name, run: () => key(n), ...o }),
    again = { again: true };
  function items(g) {
    if (g === "SPEED")
      return [
        ...["1", "2", "3", "4", "5"].map((v) => ({ name: v, on: v === opts.speed, run: () => set("speed", v) })),
        ...["off", "light", "normal"].map((v) => ({
          name: "Aim " + v,
          wide: true,
          on: opts.aim === v,
          run: () => {
            set("aim", v);
            cue("Slow aiming: " + v, "", 900);
          },
        })),
      ];
    if (g === "KEYS")
      return [
        K("OK", "ENTER"),
        K("Exit", "EXIT"),
        K("Info", "INFO"),
        K("Guide", "GUIDE"),
        K("Red", "RED", { dot: "#ff5c50" }),
        K("Green", "GREEN", { dot: "#3ccf7a" }),
        K("Yellow", "YELLOW", { dot: "#f2c94c" }),
        K("Blue", "BLUE", { dot: "#4c9dff" }),
        K("Channel \u2212", "CHANNEL_DOWN", again),
        K("Channel +", "CHANNEL_UP", again),
        K("Channels", "LIST"),
        K("Subtitles", "SUBTITLES"),
      ];
    if (g === "APPS") return apps.slice(0, 16).map((a) => ({ name: a.name, run: () => send({ t: "launch", id: a.id }) }));
    if (g === "INPUTS") return inputs.slice(0, 12).map((d) => ({ name: d.name, run: () => send({ t: "input", id: d.id }) }));
    if (g === "MEDIA")
      return [
        K("Rewind", "REWIND", again),
        K("Play", "PLAY"),
        K("Pause", "PAUSE"),
        K("Forward", "FAST_FORWARD", again),
        K("Stop", "STOP"),
        K("Mute", "MUTE", again),
        K("Volume \u2212", "VOLUME_DOWN", again),
        K("Volume +", "VOLUME_UP", again),
      ];
    const pops = opts.kbpop === "on";
    return [
      { name: "Pop-up " + (pops ? "on" : "off"), on: pops, run: () => set("kbpop", pops ? "off" : "on") },
      { name: "Settings", run: openSettings },
    ];
  }
  const NONE = { APPS: "The TV hasn't told its apps yet", INPUTS: "The TV hasn't told its inputs yet" };
  let playing = true;
  const TAP = {
    KEYS: () => key("BACK"),
    APPS: () => key("HOME"),
    INPUTS: () => key("MENU"),
    // the TV doesn't say whether something plays, so the button does the other thing each time, and says which
    MEDIA: () => {
      key(playing ? "PAUSE" : "PLAY");
      playing = !playing;
      $("playName").textContent = playing ? "Pause" : "Play";
    },
    TYPE: () => side.open("the button"),
    // again: a new pointer connection, for a TV that holds the pointer in a small area
    SPEED: () => {
      if (mode === "pointer") {
        send({ t: "renew" });
        cue("Pointer reset", "", 900);
      }
      setMode("pointer");
    },
  };
  function show(g, b) {
    hide();
    from = { g, b };
    list = items(g);
    box.className = g === "SPEED" ? "down" : "";
    box.replaceChildren(
      ...list.map((it) => {
        const e = document.createElement("button");
        e.tabIndex = -1;
        e.textContent = it.name;
        if (it.dot) e.style.color = it.dot;
        e.className = (it.warn ? "warn " : "") + (it.wide ? "wide " : "") + (it.on ? "on" : "");
        e.addEventListener("click", () => {
          if (!byTouch) return;
          run(it, "tapped");
        });
        return e;
      }),
    );
    if (!list.length) box.append(Object.assign(document.createElement("span"), { className: "empty", textContent: NONE[g] }));
    box.hidden = false;
    b.classList.add("held");
    byTouch = false;
    keepAwake();
    later();
  }
  function later() {
    clearTimeout(timer);
    timer = setTimeout(hide, 8000, "nothing, ran out");
  }
  function hide(why) {
    clearTimeout(timer);
    if (box.hidden) return;
    box.hidden = true;
    mark(null);
    from.b.classList.remove("held");
    if (why) plog("menu " + from.g + ": " + why);
    from = null;
  }
  function mark(e) {
    if (hit === e) return;
    if (hit) hit.classList.remove("hit");
    hit = e;
    if (e) e.classList.add("hit");
  }
  function run(it, how) {
    const g = from.g;
    plog("menu " + g + ": " + it.name + ", " + how);
    if (it.again && how === "tapped") later();
    else hide();
    it.run();
    if (g !== "TYPE" && g !== "SPEED") cue(it.name, "", 600);
  }
  function attach(b, g) {
    let id = null,
      x0 = 0,
      y0 = 0,
      t = null,
      open = false;
    b.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      if (id !== null) return;
      const mine = from && from.b === b;
      hide(mine ? "nothing, closed" : "");
      if (mine) return;
      id = e.pointerId;
      x0 = e.clientX;
      y0 = e.clientY;
      open = false;
      try {
        b.setPointerCapture(id);
      } catch (_) {}
      b.classList.add("held");
      t = setTimeout(() => {
        open = true;
        show(g, b);
      }, HOLD);
    });
    b.addEventListener("pointermove", (e) => {
      if (e.pointerId !== id) return;
      const far = Math.hypot(e.clientX - x0, e.clientY - y0);
      if (!open && far > SLIDE) {
        clearTimeout(t);
        open = true;
        show(g, b);
      }
      if (open) {
        const o = document.elementFromPoint(e.clientX, e.clientY);
        mark(o && o.parentNode === box && o.tagName === "BUTTON" ? o : null);
      }
    });
    const up = (e) => {
      if (e.pointerId !== id) return;
      id = null;
      clearTimeout(t);
      if (!open) {
        b.classList.remove("held");
        if (e.type === "pointerup") TAP[g]();
        return;
      }
      if (!from) return;
      const i = hit ? [...box.children].indexOf(hit) : -1,
        o = document.elementFromPoint(e.clientX, e.clientY);
      if (e.type === "pointerup" && i >= 0) run(list[i], "slid to");
      else if (o && b.contains(o))
        setTimeout(() => {
          byTouch = true;
        }, 0);
      else hide("nothing, let go beside it");
    };
    b.addEventListener("pointerup", up);
    b.addEventListener("pointercancel", up);
  }
  // a touch beside it only closes it, and doesn't click anything on the TV
  addEventListener(
    "pointerdown",
    (e) => {
      if (!from || !byTouch || box.contains(e.target) || (e.target.closest && e.target.closest("button.more"))) return;
      e.preventDefault();
      e.stopPropagation();
      hide("nothing, touched beside it");
    },
    true,
  );
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) hide();
  });
  document.querySelectorAll("#buttons button").forEach((b) => attach(b, b.dataset.g));
  attach(document.querySelector("#top button[data-m=pointer]"), "SPEED");
  return {
    hide,
    // opened by a button of the remote: then it is tapped
    open: (g) => {
      show(g, document.querySelector(`#buttons button[data-g=${g}]`));
      byTouch = true;
    },
    isOpen: (g) => !!from && from.g === g,
  };
})();
document.querySelectorAll("#top button:not(.more)").forEach((b) =>
  b.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    more.hide();
    setMode(b.dataset.m);
  }),
);
track($("strip"), (dx, dy) => scrollPx(-dy), glideOn);

// Commands of TV Buttons that need the page.
function button(n) {
  glideOff();
  if (n === "KEYBOARD") {
    more.hide();
    if (side.isOpen()) side.close("a button");
    else side.open("a button");
  } else if (n === "INPUTS") {
    side.close("a button");
    if (more.isOpen("INPUTS")) more.hide("a button");
    else more.open("INPUTS");
  } else if (n === "NEXT_MODE") {
    more.hide();
    setMode(MODES[(MODES.indexOf(mode) + 1) % 3]);
    cue(mode[0].toUpperCase() + mode.slice(1), "", 900);
  }
}

// Physical d-pad and BACK arrive as keys (see the web view entity's button options).
const KEYS = { ArrowUp: "UP", ArrowDown: "DOWN", ArrowLeft: "LEFT", ArrowRight: "RIGHT", Enter: "ENTER", Escape: "BACK" };
addEventListener("keydown", (e) => {
  if (chKey(e, true)) return;
  const n = KEYS[e.key];
  if (n) {
    key(side.dpad(n));
    e.preventDefault();
  }
});
addEventListener("keyup", (e) => {
  chKey(e, false);
});
document.addEventListener("touchmove", (e) => e.preventDefault(), { passive: false });
