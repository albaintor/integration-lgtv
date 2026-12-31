// The settings.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
// Kept by the integration, so they are the same wherever the page is shown. Built afresh after every change.
const settings = $("settings");
let started = false;
function setOptions(m) {
  opts = m.v;
  version = m.version;
  if (document.documentElement.dataset.theme !== opts.theme) {
    document.documentElement.dataset.theme = opts.theme;
    if (!document.body.classList.contains("offline")) ACC = themeRgb();
  }
  glide.on = opts.glide === "on";
  if (!glide.on) glideOff();
  $("speedNow").textContent = "Speed " + opts.speed;
  document.body.classList.toggle("stripleft", opts.strip === "left");
  document.body.classList.toggle("nostrip", opts.strip === "off");
  sizeCanvas();
  if (mode === "circle" && !fx.running) drawIdleRing();
  if (!started && opts.start !== "last") setMode(opts.start);
  started = true;
  side.build();
  if (!settings.hidden) showSettings();
}
function el(tag, props, ...kids) {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...kids);
  return e;
}
function btn(text, on, fn, cls) {
  // on click: the finger mustn't reach what the next screen shows there
  const b = el("button", { tabIndex: -1, textContent: text, className: on ? "on" : cls || "" });
  b.addEventListener("click", fn);
  return b;
}
const row = (name, ...what) => el("div", { className: "set" }, el("span", { textContent: name }), ...what);
const set = (k, v) => send({ t: "set", k, v });
const choice = (name, k, all) =>
  row(name, el("div", { className: "seg" }, ...Object.entries(all).map(([v, t]) => btn(t, opts[k] === v, () => set(k, v)))));
const stepper = (name, v, fn) =>
  row(
    name,
    btn("\u2212", false, () => v > 1 && fn(v - 1), "go"),
    el("output", { textContent: v }),
    btn("+", false, () => v < 5 && fn(v + 1), "go"),
  );
function showSettings() {
  const h = (t) => el("h2", { textContent: t }),
    onOff = { on: "On", off: "Off" };
  settings.replaceChildren(
    el(
      "header",
      {},
      el("b", { textContent: "Settings" }),
      btn("Done", false, () => {
        settings.hidden = true;
      }),
    ),
    h("Look"),
    choice("Theme", "theme", { classic: "Classic", fire: "Fire", miami: "Miami", terminal: "Terminal" }),
    choice("Touch effects", "effects", onOff),
    h("Pointer"),
    stepper("Speed", Number(opts.speed), (v) => set("speed", String(v))),
    choice("Slow aiming", "aim", { off: "Off", light: "Light", normal: "Normal" }),
    choice("Starts in", "start", { last: "Last", pointer: "Pointer", swipe: "Swipe", circle: "Circle" }),
    h("Scrolling"),
    stepper("Speed", Number(opts.scrollspeed), (v) => set("scrollspeed", String(v))),
    choice("Direction", "scroll", { normal: "Normal", reversed: "Reversed" }),
    choice("Glide on after a flick", "glide", { off: "Off", on: "On" }),
    choice("Scroll strip", "strip", { left: "Left", right: "Right", off: "Off" }),
    h("Keyboard"),
    choice("Open when the TV has a text field", "kbpop", onOff),
    row(
      "Letters",
      btn(side.lettersName() + "\u2026", false, () => set("letters", side.nextLetters()), "go"),
    ),
    el("p", { textContent: "LG TV Trackpad " + version }),
  );
}
function openSettings() {
  more.hide();
  settings.hidden = false;
  showSettings();
  settings.scrollTop = 0;
}

// --- everything is there: start
setMode(mode);
connect();
