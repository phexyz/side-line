// End-to-end phone UI test against a running replay server (Playwright, iPhone 13 emulation).
// usage: APP_TOKEN=t PORT=8765 REPLAY_START=Q4 python -m app.server.main &  then
//        NODE_PATH=/opt/node-tools/node_modules node app/scripts/e2e_ui.js http://localhost:8765 t app/screenshots
const { chromium, devices } = require('playwright');
const fs = require('fs');
const [BASE, TOKEN, SHOTS] = process.argv.slice(2);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const results = [];
const check = (name, ok, detail) => { results.push({ name, ok: !!ok, detail }); console.log(`${ok ? 'PASS' : 'FAIL'} ${name} ${detail ? JSON.stringify(detail) : ''}`); };

(async () => {
  fs.mkdirSync(SHOTS, { recursive: true });
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ ...devices['iPhone 13'] });
  const page = await ctx.newPage();
  const frames = [];
  page.on('websocket', (ws) => {
    ws.on('framereceived', (f) => { try { const m = JSON.parse(f.payload); if (m.t !== 'ping' && m.t !== 'state') frames.push({ at: Date.now(), dir: 'in', m }); else if (m.t === 'state') frames.lastState = m; } catch (e) {} });
    ws.on('framesent', (f) => { try { const m = JSON.parse(f.payload); if (m.t !== 'pong') frames.push({ at: Date.now(), dir: 'out', m }); } catch (e) {} });
  });
  page.on('dialog', (d) => d.accept());
  page.on('pageerror', (e) => check('no page JS errors', false, String(e)));
  const shot = async (name) => { await page.screenshot({ path: `${SHOTS}/${name}.png` }); console.log('shot', name); };
  const api = async (path) => (await page.request.get(`${BASE}${path}`, { headers: { 'X-App-Token': TOKEN } })).json();
  const waitFor = async (pred, ms = 5000) => { const t0 = Date.now(); while (Date.now() - t0 < ms) { const v = pred(); if (v) return v; await sleep(20); } return null; };
  const lastIn = (t, after = 0) => [...frames].reverse().find((f) => f.dir === 'in' && f.m.t === t && f.at >= after);
  const hold = async (sel, ms = 800) => {
    await page.$eval(sel, (el) => el.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, cancelable: true, pointerType: 'touch' })));
    await sleep(ms);
    await page.$eval(sel, (el) => el.dispatchEvent(new PointerEvent('pointerup', { bubbles: true, pointerType: 'touch' })));
  };

  // 0. bad token is rejected
  const bad = await page.request.get(`${BASE}/api/state?token=nope`);
  check('HTTP rejects bad token', bad.status() === 401, bad.status());

  // 1. load page (token in URL is moved to localStorage and stripped from the address bar)
  await page.goto(`${BASE}/?token=${TOKEN}`);
  await waitFor(() => frames.lastState, 5000);
  check('token stripped from URL', !page.url().includes('token='), page.url());
  check('viewport is iPhone 13', page.viewportSize().width === 390, page.viewportSize());
  await shot('01_loaded');

  // 2. select LAL@SAS replay via the game dialog with a custom start just before the Grimes three
  await page.tap('#gameBtn');
  await page.waitForSelector('#gameList button');
  await page.fill('#startInput', 'Q4@7:10');
  await shot('02_game_picker');
  const tSelect = Date.now();
  await page.locator('#gameList button', { hasText: 'LAL @ SAS' }).tap();
  await waitFor(() => frames.lastState && frames.lastState.selected && frames.lastState.selected.replay_start === 'Q4@7:10', 5000);
  const st0 = frames.lastState;
  check('selected LAL@SAS replay', st0.selected.home_ticker === 'KXNBAGAME-26NOV27LALSAS-SAS', st0.selected);

  // 3. buttons blocked while disarmed
  await page.tap('[data-btn="AWAY3"]');
  let a = await waitFor(() => lastIn('ack', tSelect));
  check('disarmed tap is skipped', a && a.m.go === false && a.m.reason === 'disarmed', a && a.m.reason);
  await sleep(1100);

  // 4. ARM
  await page.tap('#armBtn');
  await waitFor(() => frames.lastState.risk.armed, 3000);
  check('armed', frames.lastState.risk.armed);
  await sleep(400);
  await shot('03_armed');

  // 5. wait for the Grimes three cue (AWAY +3, Q4 7:03) and tap AWAY +3 at once, then a double tap
  const cue = await waitFor(() => lastIn('cue', tSelect) && lastIn('cue', tSelect).m.text.includes('Grimes') && lastIn('cue', tSelect), 40000);
  check('Grimes cue shown', !!cue, cue && cue.m);
  const stPre = frames.lastState;
  await sleep(250);                                   // ~human reaction after seeing the cue
  const tTap = Date.now();
  await page.tap('[data-btn="AWAY3"]');
  await sleep(120);
  await page.tap('[data-btn="AWAY3"]');               // accidental double tap
  await sleep(120);
  await page.tap('[data-btn="AWAY2"]');               // mis-tap "correction" for the same basket
  await waitFor(() => frames.filter((f) => f.dir === 'in' && f.m.t === 'ack' && f.at >= tTap).length >= 3, 3000);
  const acks = frames.filter((f) => f.dir === 'in' && f.m.t === 'ack' && f.at >= tTap).map((f) => f.m);
  const first = acks[0], second = acks[1], third = acks[2];
  check('AWAY3 went and filled', first && first.go && first.filled > 0, first);
  check('double tap deduped', second && second.go === false && second.reason === 'double_tap', second && second.reason);
  check('same-team other button deduped', third && third.go === false && third.reason === 'double_tap', third && third.reason);
  check('fill price <= limit', first && first.vwap <= first.limit + 1e-9, { vwap: first && first.vwap, limit: first && first.limit });
  await sleep(600);
  const stAfter = frames.lastState;
  check('position is AWAY (home NO)', stAfter.pos_side === 'away' && stAfter.position < 0, { pos: stAfter.position, side: stAfter.pos_side });
  check('resting exit posted', stAfter.open_exits === 1, stAfter.open_exits);
  await shot('04_away3_filled');

  // 6. UNDO flattens the play
  await sleep(2000);
  const tUndo = Date.now();
  await page.tap('#undoBtn');
  const u = await waitFor(() => lastIn('undo', tUndo), 3000);
  await sleep(500);
  check('UNDO ok and flat', u && u.m.ok && Math.abs(frames.lastState.position) < 1e-6, { undo: u && u.m, pos: frames.lastState.position });
  check('exit cancelled by UNDO', frames.lastState.open_exits === 0, frames.lastState.open_exits);
  await shot('05_after_undo');

  // 7. Doncic +2 (AWAY2) at ~71 s: take it and let the exit manager work for H=30 s
  const cue2 = await waitFor(() => { const c = lastIn('cue', tUndo); return c && c.m.text.includes('Doncic') && c; }, 60000);
  check('Doncic cue shown', !!cue2, cue2 && cue2.m.text);
  await sleep(250);
  const tTap2 = Date.now();
  await page.tap('[data-btn="AWAY2"]');
  const a2 = await waitFor(() => lastIn('ack', tTap2), 3000);
  check('AWAY2 decision', a2 && a2.m.go, a2 && a2.m);
  await sleep(1500);
  await shot('06_away2_filled');
  await sleep(1000 * (Number(process.env.EXIT_H || 60) + 1.5));   // past the exit window H (default 60 s)
  const stExit = frames.lastState;
  check('exit no longer resting after H (maker_hold)', stExit.open_exits === 0, { open_exits: stExit.open_exits, pos: stExit.position, pnl: stExit.pnl });
  check('P&L shown in UI', /\$/.test(await page.textContent('#pnl')), await page.textContent('#pnl'));
  await shot('07_after_exit_window');

  // 8. KILL (hold) blocks new entries
  await hold('#killBtn');
  await waitFor(() => frames.lastState.risk.killed, 3000);
  check('kill switch engaged', frames.lastState.risk.killed);
  const tK = Date.now();
  await page.tap('[data-btn="HOME2"]');
  const ak = await waitFor(() => lastIn('ack', tK), 3000);
  check('tap while killed is blocked', ak && !ak.m.go && ak.m.reason.startsWith('killed'), ak && ak.m.reason);
  await page.tap('#armBtn');
  await sleep(400);
  check('cannot re-arm while killed', !frames.lastState.risk.armed);
  await shot('08_killed');

  // 9. FLATTEN (hold) closes any leftover position
  await hold('#flatBtn');
  await sleep(700);
  check('FLATTEN leaves no position', Math.abs(frames.lastState.position) < 1e-6, frames.lastState.position);
  await shot('09_flattened');

  // 10. reset kill from the settings menu and show the session summary
  await page.tap('#menuBtn');
  await page.tap('#resetKill');
  await sleep(400);
  check('kill reset', !frames.lastState.risk.killed);
  await page.tap('#sumBtn');
  await page.waitForFunction(() => document.querySelector('#sumOut').textContent.length > 10);
  await shot('10_summary');
  const summ = await api('/api/summary');
  check('summary endpoint', typeof summ.pnl_marked === 'number', { pnl_marked: summ.pnl_marked, presses: summ.presses, filled: summ.entries_filled, latency: summ.latency_ms });

  fs.writeFileSync(`${SHOTS}/e2e_frames.json`, JSON.stringify({ results, frames: frames.filter((f) => f.m.t !== 'state') }, null, 1));
  await browser.close();
  const fails = results.filter((r) => !r.ok).length;
  console.log(`\n${results.length - fails}/${results.length} checks passed`);
  process.exit(fails ? 1 : 0);
})().catch((e) => { console.error(e); process.exit(2); });
