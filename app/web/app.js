// Courtside phone client. Plain JS, no build step.
// Fires on pointerdown (never click), keeps one WebSocket open with a 250 ms heartbeat, never replays taps.
"use strict";
(() => {
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => Array.from(document.querySelectorAll(s));
  const now = () => performance.timeOrigin + performance.now();   // phone wall clock, ms (sub-ms)

  // ---------------------------------------------------------------- token (URL -> localStorage)
  let token = null;
  try {
    const u = new URL(location.href);
    const t = u.searchParams.get("token");
    if (t) { localStorage.setItem("cs_token", t); u.searchParams.delete("token"); history.replaceState(null, "", u.pathname); }
    token = localStorage.getItem("cs_token");
  } catch (e) { token = new URL(location.href).searchParams.get("token"); }
  if (!token) token = prompt("App token (APP_TOKEN from the server)") || "";

  const pageId = Math.random().toString(16).slice(2, 6);
  let seqN = 0, ws = null, lastMsg = 0, backoff = 300, state = null, mode = "?";
  let lastCue = null, soundOn = true, wakeLock = null, replayStart = "Q4", replaySpeed = 1;

  // ---------------------------------------------------------------- feedback
  let actx = null;
  function tick(freq = 880, ms = 40) {
    if (!soundOn) return;
    try {
      actx = actx || new (window.AudioContext || window.webkitAudioContext)();
      const o = actx.createOscillator(), g = actx.createGain();
      o.frequency.value = freq; g.gain.value = 0.15; o.connect(g); g.connect(actx.destination);
      o.start(); o.stop(actx.currentTime + ms / 1000);
    } catch (e) {}
  }
  function buzz(pattern) {
    if (navigator.vibrate) { try { navigator.vibrate(pattern); return; } catch (e) {} }
    try { $("#hapticLbl").click(); } catch (e) {}          // iOS 18+ switch-checkbox haptic
  }
  function flash(color) {
    const f = $("#flash"); f.style.background = color; f.classList.add("show");
    requestAnimationFrame(() => requestAnimationFrame(() => f.classList.remove("show")));
  }
  const C = { ok: "#19c37d", warn: "#f5b301", bad: "#ff4d4f" };
  function setLast(text, cls) { const el = $("#last"); el.textContent = text; el.style.color = cls ? C[cls] : ""; }

  // ---------------------------------------------------------------- socket
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(token)}`);
    ws.onopen = () => { backoff = 300; lastMsg = now(); setConn(); };
    ws.onmessage = (ev) => { lastMsg = now(); onMsg(JSON.parse(ev.data)); };
    ws.onclose = (ev) => {
      setConn();
      if (ev.code === 4401) { setLast("bad token — fix it in the URL (?token=…)", "bad"); localStorage.removeItem("cs_token"); return; }
      setTimeout(connect, backoff); backoff = Math.min(4000, backoff * 2);
    };
    ws.onerror = () => {};
  }
  function send(o) { if (ws && ws.readyState === 1) { ws.send(JSON.stringify(o)); return true; } return false; }
  function live() { return ws && ws.readyState === 1 && now() - lastMsg < 2000; }
  function setConn() {
    const d = $("#conn"), r = state && state.rtt && state.rtt.med;
    d.className = "dot " + (!live() ? "bad" : r == null ? "warn" : r < 80 ? "ok" : r < 150 ? "warn" : "bad");
  }
  // trust heartbeats, not onclose (mobile sockets die silently)
  setInterval(() => {
    setConn();
    if (ws && ws.readyState === 1 && now() - lastMsg > 2500) { try { ws.close(); } catch (e) {} }
  }, 250);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) { requestWake(); if (!live()) { try { ws.close(); } catch (e) {} } } });
  window.addEventListener("pageshow", () => { if (!live()) connect(); });

  // ---------------------------------------------------------------- messages
  function onMsg(m) {
    switch (m.t) {
      case "ping": send({ t: "pong", ts: m.ts, tc: now() }); break;
      case "hello": mode = m.mode; break;
      case "state": state = m; render(m); break;
      case "ack": onAck(m); break;
      case "cue": onCue(m); break;
      case "undo": case "flatten": case "kill":
        setLast(`${m.t.toUpperCase()} ${m.ok ? "ok" : "FAILED"} ${m.qty != null ? "qty " + m.qty : ""} ${m.reason || m.error || ""}`, m.ok ? "warn" : "bad");
        buzz([30, 40, 30]); break;
      case "toast": setLast(m.msg, m.level === "ok" ? "ok" : "bad"); if (m.level !== "ok") { buzz([80, 60, 80]); flash(C.bad); } break;
      case "markets": showGames(m.markets); break;
    }
  }

  const fmtC = (p) => (p == null ? "–" : Math.round(p * 100));
  const money = (x) => (x == null ? "–" : (x < 0 ? "-$" : "$") + Math.abs(x).toLocaleString(undefined, { maximumFractionDigits: 0 }));
  function clockStr(s) { if (s == null) return "–"; const m = Math.floor(s / 60), r = s - m * 60; return m > 0 ? `${m}:${String(Math.floor(r)).padStart(2, "0")}` : r.toFixed(1); }

  function render(s) {
    const sel = s.selected || {};
    const hc = sel.home_code || "HOME", ac = sel.away_code || "AWAY";
    $("#gameBtn").textContent = sel.title || "— pick game —";
    $$('[data-team="home"]').forEach((e) => (e.textContent = hc));
    $$('[data-team="away"]').forEach((e) => (e.textContent = ac));
    $("#homeCode1").textContent = hc;
    const m = $("#mode"); m.textContent = s.mode.toUpperCase(); m.className = "badge " + s.mode;
    const q = s.quote || {};
    $("#px").textContent = `${fmtC(q.bid)}/${fmtC(q.ask)}`;
    const g = s.game || {};
    $("#clock").textContent = g.period ? `${g.period > 4 ? "OT" : "Q" + g.period} ${clockStr(g.clock)}` : "–";
    $("#clockSrc").textContent = `clock · ${g.src || "?"}`;
    $("#score").textContent = g.home != null ? `${g.away}-${g.home}` : "–";
    $("#scoreLbl").textContent = `score ${ac}-${hc}`;
    $("#pos").textContent = s.pos_qty ? `${Math.round(s.pos_qty)} ${s.pos_side === "home" ? hc : ac}` : "flat";
    const p = $("#pnl"); p.textContent = money(s.pnl); $("#pnlLbl").textContent = `P&L marked · fee ${money(s.fees)}`; p.className = "mid " + (s.pnl > 0 ? "pos" : s.pnl < 0 ? "neg" : "");
    const r = s.rtt || {}, l = s.lat || {};
    $("#lat").textContent = `${r.med == null ? "–" : Math.round(r.med)}ms · ${l.tap_to_ack_ms == null ? "–" : Math.round(l.tap_to_ack_ms)}ms`;
    const rk = s.risk || {};
    const arm = $("#armBtn"); arm.classList.toggle("on", !!rk.armed); arm.textContent = rk.killed ? "KILLED" : rk.armed ? "ARMED" : "ARM";
    $("#killBtn").classList.toggle("on", !!rk.killed);
    for (const b of $$(".fire")) {
      const info = (s.buttons || {})[b.dataset.btn];
      const h = b.querySelector(".hint");
      const off = !rk.armed || rk.killed || !info || !info.go;
      b.classList.toggle("off", off);
      if (!info) { h.textContent = ""; continue; }
      h.textContent = info.go ? `≤${fmtC(info.limit)}→${fmtC(info.fair)} ×${info.count}` : info.reason.replace(/_/g, " ");
    }
    const cap = rk.phone_cap_usd != null ? rk.phone_cap_usd : rk.max_usd_per_play;
    if ($("#capInput") && document.activeElement !== $("#capInput") && cap != null) $("#capInput").value = cap;
  }

  // ---------------------------------------------------------------- firing
  function fire(btn, el) {
    const tc = now();
    el.classList.add("down"); setTimeout(() => el.classList.remove("down"), 120);
    if (!live()) { flash(C.bad); buzz([200]); setLast("OFFLINE — tap dropped (never replayed)", "bad"); return; }
    const seq = `${pageId}-${++seqN}`;
    send({ t: "fire", btn, seq, tc });
    tick(btn.startsWith("HOME") ? 990 : 660);
    buzz(15);
    if (lastCue && tc - lastCue.t < 4000) { lastCue.react = Math.round(tc - lastCue.t); }
  }
  let lastFill = null;          // {text, at}: a deduped double tap must not hide the fill it duplicated
  function onAck(a) {
    const react = lastCue && lastCue.react ? ` · reaction ${lastCue.react}ms` : "";
    if (!a.go && a.reason === "double_tap" && lastFill && now() - lastFill.at < 3000) {
      setLast(`${lastFill.text} · double tap ignored`, "ok");
      return;
    }
    if (a.go && a.filled > 0) {
      flash(C.ok); buzz([25, 30, 25]);
      const text = `${a.btn} FILLED ${a.filled} @ ${fmtC(a.vwap)}c (≤${fmtC(a.limit)}, fair ${fmtC(a.fair)}) ${Math.round(a.lat.tap_to_ack_ms)}ms${react}`;
      lastFill = { text, at: now() };
      setLast(text, "ok");
    } else if (a.go) {
      flash(C.warn); setLast(`${a.btn} sent, no fill ≤${fmtC(a.limit)}c ${a.error || ""}${react}`, "warn");
    } else {
      flash(a.reason === "disarmed" || a.reason.startsWith("killed") ? C.bad : C.warn);
      setLast(`${a.btn} skipped: ${a.reason.replace(/_/g, " ")}${a.dup ? " (dup)" : ""}${react}`, "warn");
    }
    if (lastCue) lastCue.react = null;
  }
  function onCue(c) {
    const el = $("#cue");
    const sel = (state && state.selected) || {};
    const code = c.team === "home" ? sel.home_code : sel.away_code;
    el.textContent = `${code} +${c.points}  ·  ${c.clock}  ·  ${c.text}`;
    el.className = "cue " + c.team;
    lastCue = { t: now(), react: null };
    clearTimeout(onCue.h); onCue.h = setTimeout(() => el.classList.add("hidden"), 2500);
  }

  for (const b of $$(".fire")) {
    b.addEventListener("pointerdown", (e) => { e.preventDefault(); fire(b.dataset.btn, b); }, { passive: false });
    b.addEventListener("contextmenu", (e) => e.preventDefault());
  }

  function holdButton(el, ms, action) {
    let h = null;
    const start = (e) => { e.preventDefault(); el.classList.add("holding"); h = setTimeout(() => { el.classList.remove("holding"); h = null; action(); }, ms); };
    const cancel = () => { el.classList.remove("holding"); if (h) { clearTimeout(h); h = null; } };
    el.addEventListener("pointerdown", start, { passive: false });
    ["pointerup", "pointerleave", "pointercancel"].forEach((t) => el.addEventListener(t, cancel));
  }
  $("#undoBtn").addEventListener("pointerdown", (e) => { e.preventDefault(); if (!send({ t: "undo", seq: `${pageId}-u${++seqN}` })) setLast("OFFLINE", "bad"); buzz(30); }, { passive: false });
  holdButton($("#flatBtn"), 600, () => { send({ t: "flatten" }); buzz([40, 40, 40]); });
  holdButton($("#killBtn"), 600, () => { send({ t: "kill", flatten: false }); buzz([200]); flash(C.bad); });
  $("#armBtn").addEventListener("pointerdown", (e) => {
    e.preventDefault(); requestWake();
    const armed = state && state.risk && state.risk.armed;
    send({ t: armed ? "disarm" : "arm" }); buzz(20);
  }, { passive: false });

  // ---------------------------------------------------------------- dialogs
  const gamesDlg = $("#games"), menuDlg = $("#menu");
  $$("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
  $("#gameBtn").addEventListener("click", () => { $("#gameList").textContent = "loading…"; gamesDlg.showModal(); send({ t: "markets" }); });
  function showGames(list) {
    const box = $("#gameList"); box.innerHTML = "";
    $("#replayOpts").classList.toggle("hidden", mode !== "replay");
    if (!list.length) { box.textContent = "no open KXNBAGAME markets"; return; }
    for (const g of list) {
      const b = document.createElement("button");
      const when = g.start ? new Date(g.start).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "";
      b.innerHTML = `<b>${g.title}</b><small>${g.id} ${when} ${g.home_bid ? "· home " + fmtC(+g.home_bid) + "/" + fmtC(+g.home_ask) : ""}</small>`;
      b.addEventListener("click", () => {
        const custom = ($("#startInput") && $("#startInput").value.trim().toUpperCase()) || "";
        send({ t: "select", id: g.id, start: /^(Q[1-4]|OT)(@\d{1,2}:\d{2})?$/.test(custom) ? custom : replayStart, speed: replaySpeed });
        gamesDlg.close();
      });
      box.appendChild(b);
    }
  }
  function seg(id, cb) {
    $$(`#${id} button`).forEach((b) => b.addEventListener("click", () => {
      $$(`#${id} button`).forEach((x) => x.classList.remove("on")); b.classList.add("on"); cb(b.dataset.v);
    }));
  }
  seg("startSeg", (v) => (replayStart = v));
  seg("speedSeg", (v) => (replaySpeed = +v));
  $("#menuBtn").addEventListener("click", () => menuDlg.showModal());
  $("#capSet").addEventListener("click", () => { const v = parseFloat($("#capInput").value); if (v > 0) send({ t: "set_cap", usd: v }); });
  $("#clkSet").addEventListener("click", () => {
    const raw = $("#clkInput").value.trim(); if (!raw) return;
    const secs = raw.includes(":") ? (+raw.split(":")[0]) * 60 + (+raw.split(":")[1]) : +raw;
    send({ t: "set_clock", period: +$("#perSel").value, seconds: secs });
  });
  $("#cueChk").addEventListener("change", (e) => send({ t: "cues", on: e.target.checked }));
  $("#soundChk").addEventListener("change", (e) => (soundOn = e.target.checked));
  $("#resetKill").addEventListener("click", () => { if (confirm("Reset the kill switch?")) send({ t: "reset_kill" }); });
  $("#sumBtn").addEventListener("click", async () => {
    try {
      const r = await fetch(`/api/summary`, { headers: { "X-App-Token": token } });
      const s = await r.json();
      $("#sumOut").textContent = JSON.stringify({ pnl_marked: s.pnl_marked, presses: s.presses, filled: s.entries_filled,
        contracts: s.contracts_bought, fees: s.fees, position: s.position, reasons: s.reasons, play_eval: s.play_eval,
        latency_ms: s.latency_ms }, null, 1);
    } catch (e) { $("#sumOut").textContent = "summary failed: " + e; }
  });

  // ---------------------------------------------------------------- no zoom / scroll, keep awake
  document.addEventListener("gesturestart", (e) => e.preventDefault());
  document.addEventListener("dblclick", (e) => e.preventDefault(), { passive: false });
  document.addEventListener("touchmove", (e) => { if (!e.target.closest("dialog")) e.preventDefault(); }, { passive: false });
  async function requestWake() {
    try { if ("wakeLock" in navigator && (!wakeLock || wakeLock.released)) wakeLock = await navigator.wakeLock.request("screen"); } catch (e) {}
  }
  document.addEventListener("pointerdown", requestWake, { once: true });

  connect();
})();
