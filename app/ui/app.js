// AirCast TV front panel: tape shelf + receiver.
const $ = (id) => document.getElementById(id);
let state = null;
let library = [];
let lastPhase = null;
let libraryKey = "";
let selectedId = null;
let upNextTimer = null;
let upNextFor = null;
let dialDuration = 0;
let dragging = false;

// ------------------------------------------------------------ helpers
function clock(sec) {
  sec = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
  return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}
function length(sec) {
  const m = Math.round((sec || 0) / 60);
  if (!m) return "";
  const h = Math.floor(m / 60), r = m % 60;
  return h ? `${h} hr ${r ? r + " min" : ""}`.trim() : `${r} min`;
}
function whatIs(it) {
  if (!it) return { title: "", sub: "" };
  if (it.episode) return { title: it.show || it.title, sub: `Season ${it.season}, Episode ${it.episode}` };
  return { title: it.title, sub: it.year ? String(it.year) : "" };
}
function esc(s) { return String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]); }
const BANDS = ["#c8372d", "#2f6db3", "#d98a1f", "#3f8f4f", "#7b4fa3", "#1f8a8a", "#b8456e", "#5a6b2a"];
function band(name) { let h = 0; for (const c of name || "") h = (h * 31 + c.charCodeAt(0)) >>> 0; return BANDS[h % BANDS.length]; }

async function api(path, body) {
  try {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    const j = await r.json();
    if (!j.ok && j.error) toast(j.error);
    return j;
  } catch { toast("AirCast isn't responding. Close the window and open AirCast TV again."); return { ok: false }; }
}
let toastTimer;
function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove("show"), 3000);
}
function press(btn) { btn.classList.add("down"); setTimeout(() => btn.classList.remove("down"), 150); }
const active = () => state && (state.phase === "playing" || state.phase === "connecting");
function canSeek() { return state && state.item && ["playing", "paused", "connecting"].includes(state.phase) && dialDuration > 0; }

// ------------------------------------------------------------ tuning dial
function buildDial(duration) {
  dialDuration = duration;
  const svg = $("dialSvg"), dial = $("dial");
  dial.querySelectorAll(".dial-label").forEach((n) => n.remove());
  svg.innerHTML = "";
  if (!duration) return;
  const mins = duration / 60;
  const step = [5, 10, 15, 20, 30, 60].find((s) => mins / s <= 9) || 60;
  const ns = "http://www.w3.org/2000/svg";
  svg.setAttribute("viewBox", "0 0 1000 60");
  const played = document.createElementNS(ns, "rect");
  played.setAttribute("class", "played"); played.setAttribute("x", 0); played.setAttribute("y", 2);
  played.setAttribute("height", 24); played.setAttribute("width", 0); played.id = "played";
  svg.appendChild(played);
  for (let m = 0; m <= mins; m++) {
    const x = (m * 60 / duration) * 1000;
    const big = m % step === 0, mid = !big && m % 5 === 0;
    if (!big && !mid && mins > 150) continue;
    const l = document.createElementNS(ns, "line");
    l.setAttribute("x1", x); l.setAttribute("x2", x); l.setAttribute("y1", 2); l.setAttribute("y2", big ? 26 : mid ? 18 : 11);
    l.setAttribute("class", "tick" + (big ? " big" : mid ? " mid" : ""));
    l.setAttribute("vector-effect", "non-scaling-stroke");
    svg.appendChild(l);
    if (big) {
      const lab = document.createElement("span");
      lab.className = "dial-label";
      lab.style.left = `${(m * 60 / duration) * 100}%`;
      lab.textContent = m < 60 ? String(m) : `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}`;
      dial.appendChild(lab);
    }
  }
}
function setNeedle(pos) {
  const n = $("needle");
  if (!dialDuration) { n.style.display = "none"; return; }
  const pct = Math.min(100, Math.max(0, pos / dialDuration * 100));
  n.style.display = "block";
  n.style.left = `${pct}%`;
  $("played")?.setAttribute("width", pct * 10);
  const d = $("dial");
  d.setAttribute("aria-valuemax", Math.round(dialDuration));
  d.setAttribute("aria-valuenow", Math.round(pos));
  d.setAttribute("aria-valuetext", `${clock(pos)} of ${clock(dialDuration)}`);
}
function dialTime(ev) {
  const r = $("dial").getBoundingClientRect();
  return Math.min(1, Math.max(0, (ev.clientX - r.left) / r.width)) * dialDuration;
}
function showGhost(t) {
  const g = $("ghost");
  g.style.display = "block";
  g.style.left = `${t / dialDuration * 100}%`;
  $("ghostTime").textContent = clock(t);
}
$("dial").addEventListener("pointermove", (e) => { if (canSeek()) showGhost(dialTime(e)); });
$("dial").addEventListener("pointerleave", () => { if (!dragging) $("ghost").style.display = "none"; });
$("dial").addEventListener("pointerdown", (e) => { if (!canSeek()) return; dragging = true; $("dial").setPointerCapture(e.pointerId); showGhost(dialTime(e)); });
$("dial").addEventListener("pointerup", (e) => {
  if (!dragging) return;
  dragging = false;
  $("ghost").style.display = "none";
  jump(dialTime(e));
});
$("dial").addEventListener("keydown", (e) => {
  if (e.key === "ArrowLeft") { e.preventDefault(); nudge(-30); }
  if (e.key === "ArrowRight") { e.preventDefault(); nudge(30); }
});

function jump(t) {
  if (!canSeek()) return;
  toast(`Going to ${clock(t)}`);
  state.jump_to = t;
  render();
  api("/api/seek", { to: t });
}
function nudge(d) {
  if (!canSeek()) return;
  const base = state.jump_to ?? state.pos;
  const t = Math.max(0, Math.min(base + d, dialDuration - 5));
  state.jump_to = t;
  render();
  toast(`Going to ${clock(t)}`);
  api("/api/nudge", { delta: d });
}

// ------------------------------------------------------------ jump knob
let knobRot = 0;
function turnKnob(clicks) {
  if (!canSeek() || !clicks) return;
  knobRot += clicks * 22.5;
  $("knob").style.setProperty("--rot", `${knobRot}deg`);
  nudge(clicks * 30);
}
(() => {
  const knob = $("knob");
  let wheelAcc = 0, dragAngle = null, dragAcc = 0;
  knob.addEventListener("wheel", (e) => {
    e.preventDefault();
    wheelAcc += e.deltaY;
    if (Math.abs(wheelAcc) >= 60) { turnKnob(wheelAcc > 0 ? 1 : -1); wheelAcc = 0; }
  }, { passive: false });
  const angle = (e) => { const r = knob.getBoundingClientRect(); return Math.atan2(e.clientY - (r.top + r.height / 2), e.clientX - (r.left + r.width / 2)) * 180 / Math.PI; };
  knob.addEventListener("pointerdown", (e) => { if (!canSeek()) return; knob.setPointerCapture(e.pointerId); dragAngle = angle(e); dragAcc = 0; });
  knob.addEventListener("pointermove", (e) => {
    if (dragAngle === null) return;
    const a = angle(e);
    let d = a - dragAngle;
    if (d > 180) d -= 360;
    if (d < -180) d += 360;
    dragAngle = a; dragAcc += d;
    knob.style.setProperty("--rot", `${knobRot + dragAcc}deg`);
    while (Math.abs(dragAcc) >= 22.5) { const c = Math.sign(dragAcc); dragAcc -= c * 22.5; knobRot += c * 22.5; nudge(c * 30); }
  });
  const end = () => { dragAngle = null; knob.style.setProperty("--rot", `${knobRot}deg`); };
  knob.addEventListener("pointerup", end);
  knob.addEventListener("pointercancel", end);
  knob.addEventListener("keydown", (e) => {
    if (["ArrowRight", "ArrowUp"].includes(e.key)) { e.preventDefault(); turnKnob(1); }
    if (["ArrowLeft", "ArrowDown"].includes(e.key)) { e.preventDefault(); turnKnob(-1); }
  });
})();

// ------------------------------------------------------------ deck keys
function play(id, start) {
  const it = library.find((i) => i.id === id);
  if (it) toast(`Starting ${whatIs(it).title}${it.episode ? `, Episode ${it.episode}` : ""}`);
  cancelUpNext();
  selectedId = id;
  api("/api/play", start === undefined ? { id } : { id, start });
}
function playKey() {
  if (!state) return;
  const cur = state.item?.id;
  if (selectedId && selectedId !== cur && state.phase !== "unpacking") return play(selectedId);
  if (state.phase === "paused" || state.phase === "error") { api("/api/resume"); toast("Resuming"); return; }
  if (active()) return;
  const pick = selectedId || continueList()[0]?.id;
  if (pick) play(pick);
  else toast("Pick something from the list first");
}
function pauseKey() {
  if (!state) return;
  if (active()) { api("/api/pause"); toast(`Paused at ${clock(state.pos)}`); }
  else if (state.phase === "paused") { api("/api/resume"); toast("Resuming"); }
}
$("kPlay").addEventListener("click", playKey);
$("kPause").addEventListener("click", pauseKey);
$("kBack").addEventListener("click", () => nudge(-30));
$("kAhead").addEventListener("click", () => nudge(30));
$("kStop").addEventListener("click", () => { api("/api/stop"); toast("Stopped. Your spot is saved."); });
$("subsSwitch").addEventListener("click", () => {
  const on = $("subsSwitch").getAttribute("aria-checked") !== "true";
  $("subsSwitch").setAttribute("aria-checked", String(on));
  $("lampSubs").className = "jewel small" + (on ? " amber" : "");
  toast(on ? "Subtitles on" : "Subtitles off");
  api("/api/subtitles", { on });
});
$("browseBtn").addEventListener("click", async () => {
  const r = await api("/api/browse");
  if (r.ok && r.item) { await loadLibrary(true); play(r.item.id); }
});
$("screenBtn").addEventListener("click", () => { toast("Mirroring your screen to the TV (no sound)"); api("/api/screen"); });
$("unPlay").addEventListener("click", () => { if (state?.next) play(state.next.id, 0); });
$("unCancel").addEventListener("click", () => { cancelUpNext(); upNextFor = state?.item?.id; $("upNext").hidden = true; });

document.addEventListener("keydown", (e) => {
  const t = e.target, tag = (t.tagName || "").toLowerCase();
  if (tag === "button" || tag === "input" || t.getAttribute("role") === "slider") return;
  if (e.key === " ") { e.preventDefault(); if (active()) { press($("kPause")); pauseKey(); } else { press($("kPlay")); playKey(); } }
  if (e.key === "ArrowLeft") { e.preventDefault(); press($("kBack")); nudge(-30); }
  if (e.key === "ArrowRight") { e.preventDefault(); press($("kAhead")); nudge(30); }
});

// ------------------------------------------------------------ up next
function cancelUpNext() { clearInterval(upNextTimer); upNextTimer = null; }
function startUpNext() {
  if (!state.next || upNextFor === state.item?.id) return;
  upNextFor = state.item?.id;
  let left = 15;
  $("unTitle").textContent = `Up next: Episode ${state.next.episode}.`;
  $("unCount").textContent = `Starting in ${left} seconds`;
  $("upNext").hidden = false;
  cancelUpNext();
  upNextTimer = setInterval(() => {
    left -= 1;
    $("unCount").textContent = `Starting in ${left} second${left === 1 ? "" : "s"}`;
    if (left <= 0) { cancelUpNext(); play(state.next.id, 0); }
  }, 1000);
}

// ------------------------------------------------------------ TV setup / pairing
let pairOpen = false;
let pairOffered = false;
let pinDigits = "";
let pairKey = "";
function openPair() {
  pairOpen = true;
  pinDigits = "";
  $("pairPanel").hidden = false;
  if (!state?.pair || ["idle", "done", "error"].includes(state.pair.phase)) api("/api/pair/scan");
  renderPair(true);
}
function closePair() {
  pairOpen = false;
  $("pairPanel").hidden = true;
  if (state?.pair && ["waiting_pin", "starting"].includes(state.pair.phase)) api("/api/pair/cancel");
}
$("pairBtn").addEventListener("click", () => (pairOpen ? closePair() : openPair()));
$("pairClose").addEventListener("click", closePair);

function pinPress(k) {
  if (k === "clr") pinDigits = "";
  else if (k === "ok") { if (pinDigits.length === 4) { api("/api/pair/pin", { pin: pinDigits }); } }
  else if (pinDigits.length < 4) pinDigits += k;
  renderPair(true);
  if (pinDigits.length === 4 && k !== "ok" && k !== "clr") setTimeout(() => { if (pinDigits.length === 4) api("/api/pair/pin", { pin: pinDigits }); }, 350);
}
function renderPair(force) {
  if (!pairOpen || !state?.pair) return;
  const p = state.pair;
  if (p.phase !== "waiting_pin" && p.phase !== "finishing") pinDigits = "";
  const key = JSON.stringify([p, pinDigits]);
  if (!force && key === pairKey) return;
  pairKey = key;
  const name = p.target?.name || "TV";
  let html = "";
  switch (p.phase) {
    case "idle":
    case "scanning":
      html = `<p class="pp-title">Looking for TVs<span class="spinner-dots"></span></p><p class="pp-note">This takes a few seconds.</p>`;
      break;
    case "list":
      html = `<p class="pp-title">TVs on your network</p>`;
      if (p.message) html += `<p class="pp-note warn">${esc(p.message)}</p>`;
      html += p.tvs.map((t) => `<div class="tv-row">
          <div><p class="tv-name">${esc(t.name)}</p><p class="tv-meta">${t.current ? "AirCast plays on this TV" : t.paired ? "Paired" : "Not paired yet"}</p></div>
          ${t.current && t.paired ? `<button class="chip" data-pair="${t.address}">Pair again</button>`
            : t.paired ? `<button class="chip chip-amber" data-use="${t.address}">Use this TV</button>`
            : `<button class="chip chip-amber" data-pair="${t.address}">Pair</button>`}
        </div>`).join("");
      html += `<div class="pp-actions"><button class="chip" data-rescan="1">Search again</button></div>`;
      break;
    case "starting":
      html = `<p class="pp-title">Asking the ${esc(name)} for a code<span class="spinner-dots"></span></p><p class="pp-note">A 4-digit code will appear on the TV screen.</p>`;
      break;
    case "waiting_pin": {
      const cells = [0, 1, 2, 3].map((i) => `<span class="${i === pinDigits.length ? "cursor" : ""}">${pinDigits[i] || ""}</span>`).join("");
      const keys = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "clr", "0", "ok"]
        .map((k) => `<button class="kp${k === "ok" ? " ok" : k === "clr" ? " clr" : ""}" data-kp="${k}">${k === "clr" ? "Clear" : k === "ok" ? "OK" : k}</button>`).join("");
      html = `<p class="pp-title">Type the code from the ${esc(name)}</p>
        <p class="pp-note">Use the keypad or your keyboard.</p>
        <div class="pin-row"><div class="pin-digits" aria-live="polite">${cells}</div><div class="keypad">${keys}</div></div>`;
      break;
    }
    case "finishing":
      html = `<p class="pp-title">Checking the code<span class="spinner-dots"></span></p>`;
      break;
    case "done":
      html = `<p class="pp-title">${esc(p.message)}</p><p class="pp-note">You're all set. AirCast will play on this TV.</p>
        <div class="pp-actions"><button class="chip chip-amber" data-close="1">Done</button></div>`;
      break;
    case "error":
      html = `<p class="pp-title">Not paired</p><p class="pp-note warn">${esc(p.message)}</p>
        <div class="pp-actions"><button class="chip chip-amber" data-rescan="1">Try again</button></div>`;
      break;
  }
  $("pairBody").innerHTML = html;
}
$("pairBody").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.kp) return pinPress(b.dataset.kp);
  if (b.dataset.pair) { pinDigits = ""; api("/api/pair/start", { address: b.dataset.pair }); state.pair.phase = "starting"; state.pair.target = state.pair.tvs.find((t) => t.address === b.dataset.pair); renderPair(true); }
  if (b.dataset.use) { api("/api/pair/use", { address: b.dataset.use }); toast("Switched TVs"); setTimeout(closePair, 600); }
  if (b.dataset.rescan) { api("/api/pair/scan"); state.pair.phase = "scanning"; renderPair(true); }
  if (b.dataset.close) closePair();
});
document.addEventListener("keydown", (e) => {
  if (!pairOpen) return;
  if (e.key === "Escape") { closePair(); return; }
  if (state?.pair?.phase !== "waiting_pin") return;
  if (/^[0-9]$/.test(e.key)) { e.preventDefault(); e.stopImmediatePropagation(); pinPress(e.key); const k = document.querySelector(`[data-kp="${e.key}"]`); k?.classList.add("down"); setTimeout(() => k?.classList.remove("down"), 120); }
  if (e.key === "Backspace") { pinDigits = pinDigits.slice(0, -1); renderPair(true); }
  if (e.key === "Enter") pinPress("ok");
}, true);

// ------------------------------------------------------------ render
function render() {
  const s = state;
  if (!s) return;
  const tvName = /tv$/i.test(s.tv.name) ? s.tv.name : `${s.tv.name} TV`;
  const noTv = s.tv.configured === false;
  $("lampTv").className = "jewel" + (s.tv.online === true ? " green" : s.tv.online === false ? " red" : "");
  $("tvText").textContent = noTv ? "No TV set up" : s.tv.online === false ? `${tvName} not answering` : tvName;

  const it = s.item;
  const sel = !it || ["idle", "ended"].includes(s.phase) ? library.find((i) => i.id === selectedId) : null;
  const w = whatIs(it);
  const dur = it?.duration || 0;
  const pos = s.jump_to ?? s.pos;
  let kicker = "", title = "", sub = "", warn = false, now = "", total = "";

  switch (s.phase) {
    case "idle":
      if (sel) {
        const sw = whatIs(sel);
        kicker = "Ready. Press Play";
        title = sw.title; sub = sw.sub || length(sel.duration);
        if (sel.pos > 30 && !sel.done) { now = clock(sel.pos); total = "where you stopped"; }
      } else {
        title = "Pick something to watch";
        sub = s.tv.online === false ? `The ${tvName} isn't answering. Is it switched on?` : "Choose from the list on the left";
        warn = s.tv.online === false;
      }
      break;
    case "unpacking":
      kicker = "Unpacking from the zip file"; title = w.title; sub = w.sub; now = `${s.percent}%`;
      break;
    case "preparing":
    case "connecting":
      kicker = `Starting on the ${tvName}`; title = w.title || "Your screen"; sub = s.message || w.sub || "One moment";
      if (it) { now = clock(pos); total = `of ${clock(dur)}`; }
      break;
    case "playing":
      kicker = s.jump_to != null ? "Going there now" : `Now showing on the ${tvName}`;
      title = w.title; sub = s.message || w.sub; warn = !!s.message;
      now = clock(pos); total = `of ${clock(dur)}`;
      break;
    case "paused":
      kicker = "Paused"; title = w.title; sub = s.message && !s.message.startsWith("Paused") ? s.message : w.sub;
      now = clock(pos); total = `of ${clock(dur)}`;
      break;
    case "ended":
      kicker = "The end"; title = w.title; sub = it?.episode ? `That was Episode ${it.episode}.` : "";
      break;
    case "screen":
      kicker = `Now showing on the ${tvName}`; title = "Your computer screen"; sub = "Picture only, no sound";
      break;
    case "error":
      kicker = "Something needs attention"; title = w.title || "Couldn't start"; sub = s.message; warn = true;
      if (it) { now = clock(pos); total = `of ${clock(dur)}`; }
      break;
  }
  if (noTv && s.phase === "idle") {
    kicker = "Welcome"; title = "Set up your TV"; sub = "Press Pair at the top right. AirCast finds the TV and asks for the code it shows.";
    now = ""; total = ""; warn = false;
    if (!pairOffered) { pairOffered = true; openPair(); }
  }
  const tools = s.app?.tools;
  if (tools && s.phase === "idle" && tools.phase !== "ok") {
    kicker = "First-time setup";
    if (tools.phase === "failed") { title = "Video tools missing"; sub = tools.message; warn = true; now = ""; total = ""; }
    else { title = "Getting the video tools ready"; sub = "This only happens once."; now = tools.phase === "downloading" ? `${tools.pct}%` : ""; total = ""; warn = false; }
  }
  renderUpdate(s);
  $("dKicker").textContent = kicker;
  $("dTitle").textContent = title;
  $("dSub").textContent = sub;
  $("dSub").classList.toggle("warn", warn);
  $("tNow").textContent = now;
  $("tTotal").textContent = total;
  $("display").classList.toggle("paused", s.phase === "paused");

  // picture tube shows a still of what's loaded or playing
  const pic = (it && s.phase !== "idle" ? (library.find((i) => i.id === it.id)?.thumb || it.thumb) : sel?.thumb) || "";
  if ($("crtImg").getAttribute("src") !== pic) $("crtImg").setAttribute("src", pic);
  $("crtNone").hidden = !!pic;
  $("crtNone").textContent = s.phase === "screen" ? "Your screen" : it?.kind === "zip" || sel?.kind === "zip" ? "Still in the zip" : "No picture";
  $("crt").classList.toggle("on", active() || s.phase === "screen");

  // dial
  const showDial = it && dur && ["playing", "paused", "connecting", "preparing", "error", "ended"].includes(s.phase);
  if (s.phase === "unpacking") {
    if (dialDuration) buildDial(0);
    let bar = $("dial").querySelector(".dial-bar");
    if (!bar) { bar = document.createElement("div"); bar.className = "dial-bar"; $("dial").appendChild(bar); }
    bar.style.width = `${s.percent}%`;
    setNeedle(0);
  } else {
    $("dial").querySelector(".dial-bar")?.remove();
    if (showDial && dialDuration !== dur) buildDial(dur);
    if (!showDial && dialDuration) buildDial(0);
    setNeedle(s.phase === "ended" ? dur : pos);
  }
  $("dial").hidden = !(showDial || s.phase === "unpacking");
  $("dial").setAttribute("aria-disabled", String(!canSeek()));
  $("dial").tabIndex = canSeek() ? 0 : -1;

  // keys: Play and Pause latch like a real deck
  $("kPlay").classList.toggle("latched", active() || s.phase === "screen");
  $("kPause").classList.toggle("latched", s.phase === "paused");
  $("kPlay").classList.toggle("ready", !active() && s.phase !== "screen" && !!((selectedId && selectedId !== it?.id) || s.phase === "paused"));
  $("kPlay").disabled = ["unpacking", "preparing"].includes(s.phase);
  $("kPause").disabled = !(active() || s.phase === "paused");
  $("kBack").disabled = $("kAhead").disabled = !canSeek();
  $("kStop").disabled = s.phase === "idle";
  $("knob").setAttribute("aria-disabled", String(!canSeek()));

  const subsOn = !!s.settings.subtitles;
  $("subsSwitch").setAttribute("aria-checked", String(subsOn));
  $("lampSubs").className = "jewel small" + (subsOn ? " amber" : "");

  const playingNow = active();
  $("lampPic").className = "jewel" + (playingNow ? (s.quality_level ? " amber" : " green") : "");
  $("picText").textContent = playingNow ? s.quality : "Picture";

  if (lastPhase && lastPhase !== s.phase && (s.phase === "playing" || s.phase === "screen")) {
    const d = $("display"); d.classList.remove("warming"); void d.offsetWidth; d.classList.add("warming");
  }
  if (s.phase === "ended") startUpNext();
  else { $("upNext").hidden = true; cancelUpNext(); if (s.phase !== "idle") upNextFor = null; }

  renderPair();
  if (s.pair?.phase === "waiting_pin" && !pairOpen) openPair();  // the TV is showing a code
  if (s.phase !== lastPhase) loadLibrary();
  else markShelf();
  lastPhase = s.phase;
}

// ------------------------------------------------------------ tape shelf
function continueList() {
  return library.filter((i) => i.pos > 30 && !i.done).sort((a, b) => b.watched_at - a.watched_at).slice(0, 3);
}
function card(it, label) {
  const tag = it.done ? "Watched" : it.pos > 30 ? `Stopped at ${clock(it.pos)}` : length(it.duration) || (it.kind === "zip" ? "In zip" : "");
  const meter = it.pos > 30 && !it.done && it.duration ? `<span class="c-meter"><i style="width:${Math.min(100, it.pos / it.duration * 100)}%"></i></span>` : "";
  const still = it.thumb ? `<img src="${it.thumb}" alt="" loading="lazy">` : `<span class="c-none">${esc(label.title)}</span>`;
  const detail = [label.detail, tag].filter(Boolean).join(", ");
  return `<button class="card${it.done ? " watched" : ""}" role="option" data-id="${it.id}" aria-selected="false">
    <span class="c-still">${still}<span class="c-badge" hidden></span>${meter}</span>
    <span class="c-title">${esc(label.title)}</span>
    <span class="c-detail">${esc(detail)}</span>
  </button>`;
}
function renderLibrary() {
  const el = $("library");
  if (!library.length) {
    el.innerHTML = `<p class="empty"><strong>No movies found yet.</strong> Anything in Videos or Downloads shows up here automatically. For anything else, use <strong>Open a file</strong>.</p>`;
    return;
  }
  let html = "";
  const cont = continueList();
  if (cont.length) {
    html += `<div class="group-head"><h3>Keep watching</h3></div>`;
    html += `<div class="cards">${cont.map((i) => card(i, i.episode ? { title: i.show, detail: `Episode ${i.episode}` } : { title: i.title, detail: i.year ? String(i.year) : "" })).join("")}</div>`;
  }
  const shows = {}, movies = [];
  for (const it of library) (it.episode ? (shows[it.show.toLowerCase()] ||= []) : movies).push(it);
  for (const eps of Object.values(shows).sort((a, b) => a[0].show.localeCompare(b[0].show))) {
    eps.sort((a, b) => a.season - b.season || a.episode - b.episode);
    const seasons = [...new Set(eps.map((e) => e.season))];
    html += `<div class="group-head"><h3>${esc(eps[0].show)}</h3><span>${seasons.length === 1 ? `Season ${seasons[0]}` : `${seasons.length} seasons`}</span></div>`;
    html += `<div class="cards">${eps.map((e) => card(e, { title: `Episode ${e.episode}`, detail: seasons.length > 1 ? `Season ${e.season}` : "" })).join("")}</div>`;
  }
  if (movies.length) {
    movies.sort((a, b) => a.title.localeCompare(b.title));
    html += `<div class="group-head"><h3>Movies</h3></div>`;
    html += `<div class="cards">${movies.map((m) => card(m, { title: m.title, detail: m.year ? String(m.year) : "" })).join("")}</div>`;
  }
  el.innerHTML = html;
  markShelf();
}
function markShelf() {
  const cur = state && state.phase !== "idle" ? state.item?.id : null;
  document.querySelectorAll(".card").forEach((b) => {
    const id = b.dataset.id;
    b.setAttribute("aria-selected", String(id === selectedId));
    const badge = b.querySelector(".c-badge");
    const txt = id === cur ? ({ paused: "Paused", unpacking: "Unpacking", preparing: "Starting", connecting: "Starting", ended: "Finished", error: "Stopped" }[state.phase] || "Playing") : "";
    badge.hidden = !txt;
    if (badge.textContent !== txt) badge.textContent = txt;
  });
}
$("library").addEventListener("click", (e) => {
  const b = e.target.closest(".card");
  if (!b) return;
  if (selectedId === b.dataset.id && state?.item?.id !== b.dataset.id) { play(b.dataset.id); return; } // second click plays
  selectedId = b.dataset.id;
  markShelf();
  render();
});
$("library").addEventListener("keydown", (e) => {
  const b = e.target.closest(".card");
  if (!b) return;
  const all = [...document.querySelectorAll(".card")];
  const i = all.indexOf(b);
  if ((e.key === "ArrowDown" || e.key === "ArrowRight") && all[i + 1]) { e.preventDefault(); all[i + 1].focus(); }
  if ((e.key === "ArrowUp" || e.key === "ArrowLeft") && all[i - 1]) { e.preventDefault(); all[i - 1].focus(); }
});

async function loadLibrary(force) {
  try {
    const j = await (await fetch("/api/library")).json();
    library = j.items;
    const key = JSON.stringify(library);
    if (force || key !== libraryKey) { libraryKey = key; renderLibrary(); }
    if (j.scanning) setTimeout(() => loadLibrary(), 1500);
  } catch { /* server restarting */ }
}

// ------------------------------------------------------------ updates
let loadedVersion = null;
let restarting = false;
function renderUpdate(s) {
  const u = s.app?.update;
  if (s.app) $("ver").textContent = `AirCast ${s.app.version}`;
  const ready = u?.phase === "ready";
  $("updateBar").hidden = !ready;
  if (ready) {
    const busy = ["playing", "paused", "preparing", "connecting", "unpacking", "screen"].includes(s.phase);
    $("updateText").textContent = busy
      ? `AirCast ${u.version} is downloaded. It starts after this, next time AirCast opens.`
      : `AirCast ${u.version} is downloaded and ready.`;
    $("updateRestart").hidden = busy;
  }
}
$("updateRestart").addEventListener("click", () => {
  restarting = true;
  $("updateRestart").disabled = true;
  $("updateText").textContent = "Restarting AirCast…";
  api("/api/update/restart");
});

// ------------------------------------------------------------ loop
async function poll() {
  try {
    const fresh = await (await fetch("/api/state")).json();
    if (state && state.jump_to != null && fresh.jump_to == null && fresh.phase === "preparing") fresh.jump_to = state.jump_to;
    if (!state && fresh.item) selectedId = fresh.item.id;
    if (fresh.app) {
      if (loadedVersion && fresh.app.version !== loadedVersion) { location.reload(); return; }
      loadedVersion = fresh.app.version;
    }
    restarting = false;
    state = fresh;
    render();
  } catch {
    if (restarting) { $("dKicker").textContent = "Updating"; $("dTitle").textContent = "Restarting AirCast"; $("dSub").textContent = "Back in a few seconds."; return; }
    $("dTitle").textContent = "AirCast has closed";
    $("dSub").textContent = "Open AirCast TV again from the Start menu.";
  }
}
window.addEventListener("pagehide", () => navigator.sendBeacon("/api/bye"));
poll();
loadLibrary();
setInterval(poll, 1000);
setInterval(() => loadLibrary(), 20000);
