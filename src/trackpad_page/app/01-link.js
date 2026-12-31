// The connection to the integration, and what the status line says.
// A chapter of the page's script: all chapters share one scope (see CONTRIBUTING.md).
const SENS = 1.6,
  ACCEL = 0.045,
  TAP_MS = 260,
  TAP_PX = 12, // how far a tap may roll from where it landed
  SCROLL = 0.6;
// For small targets: a slow finger moves the pointer less. Up to CRAWL (px per ms, about 4 mm/s) it does that part (AIM, a setting)
// of the normal distance, from STROLL (about 30 mm/s) all of it. The first LAND_MS of a touch stay on the page while the finger is
// within LAND_PX: that is it landing, or a tap, and a tap should click where the pointer was.
const CRAWL = 0.05,
  STROLL = 0.4,
  AIM = { normal: 0.35, light: 0.65, off: 1 },
  LAND_MS = 110,
  LAND_PX = 6;
const SPEEDS = { 1: 0.6, 2: 0.8, 3: 1, 4: 1.35, 5: 1.8 }, // of the pointer
  SCROLLS = { 1: 0.4, 2: 0.65, 3: 1, 4: 1.6, 5: 2.5 };
// The settings, kept by the integration: it sends them when the page connects and after every change.
let opts = { speed: "3", aim: "off", scroll: "normal", scrollspeed: "3", effects: "on" },
  version = "",
  apps = [],
  inputs = [];
let ws = null,
  accX = 0,
  accY = 0,
  accS = 0;
const $ = (id) => document.getElementById(id);
const dot = $("dot"),
  stxt = $("stxt");
// the colour of the finger's trail belongs to the theme
const themeRgb = () => getComputedStyle(document.documentElement).getPropertyValue("--rgb").trim();
let ACC = themeRgb();

// Link health. Not connected (page <-> integration, or the TV) turns the pad red with what is
// wrong. A heartbeat catches a link that died while the remote slept: no answer within 3.5 s
// and the page reconnects at once instead of dropping moves into a dead socket.
let offT = null,
  lastPong = 0;
function setOffline(on) {
  document.body.classList.toggle("offline", on);
  ACC = on ? "229,83,59" : themeRgb();
  try {
    kick();
  } catch (_) {}
}
function link(ok, now) {
  clearTimeout(offT);
  if (ok) setOffline(false);
  else if (now) setOffline(true);
  else offT = setTimeout(() => setOffline(true), 800);
}
function status(s) {
  const ok = s === "connected",
    err = s.startsWith("error");
  stxt.textContent = ok
    ? "TV connected"
    : s === "connecting"
      ? "Connecting to TV…"
      : s === "error: not paired"
        ? "Run the integration's setup first"
        : err
          ? "TV not reachable – is it on?"
          : s === "disconnected"
            ? "Reconnecting…"
            : s === "prompt"
              ? "Allow the connection on the TV"
              : s;
  dot.className = ok ? "ok" : err ? "err" : "wait";
  link(ok, err);
  side.show();
}
// What the integration tells the page, by its "t".
const HEARS = {
  status: (m) => status(m.s),
  options: (m) => setOptions(m),
  tv: (m) => {
    apps = m.apps;
    inputs = m.inputs;
  },
  text: (m) => textField(m),
  nofield: () => side.refused(),
  offer: (m) => send({ t: "take", id: m.id }), // a button of the remote for this page: yes, I'm here
  btn: (m) => button(m.n),
};
function connect() {
  const sock = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + location.pathname + "ws");
  ws = sock;
  lastPong = performance.now();
  sock.onmessage = (e) => {
    lastPong = performance.now();
    try {
      const m = JSON.parse(e.data);
      if (Object.hasOwn(HEARS, m.t)) HEARS[m.t](m);
    } catch (err) {
      plog("error: " + err);
    }
  };
  sock.onclose = () => {
    if (ws !== sock) return;
    status("disconnected");
    setTimeout(connect, 1000);
  };
}
function reconnectNow() {
  const old = ws;
  ws = null;
  status("disconnected");
  if (old) {
    old.onclose = null;
    old.onmessage = null;
    try {
      old.close();
    } catch (_) {}
  }
  connect();
}
setInterval(() => {
  if (!ws || ws.readyState !== 1) return;
  if (performance.now() - lastPong > 3500) {
    reconnectNow();
    return;
  }
  try {
    ws.send('{"t":"ping"}');
  } catch (_) {}
}, 1000);
document.addEventListener("visibilitychange", () => {
  if (document.hidden || !ws || ws.readyState !== 1) return;
  lastPong = Math.min(lastPong, performance.now() - 2500);
  try {
    ws.send('{"t":"ping"}');
  } catch (_) {}
});
const plog = (s) => send({ t: "log", s });
const send = (o) => {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify(o));
};
