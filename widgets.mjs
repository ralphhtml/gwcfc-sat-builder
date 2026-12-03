#!/usr/bin/env node
// Widget screenshots for the Guta Forecasting Center radar site (https://radar.gwcfc.net/), taken on GitHub's
// machines, with no parsing server.
//
//   node widgets.mjs --minutes 330        keep going for 330 minutes
//   node widgets.mjs --once --dry         one pass, upload nothing (pictures are written to ./out)
//
// Every home-screen widget is a picture. The site (widget.php) keeps the list of widgets people's phones ask for.
// Round and round: this asks for that list, opens the public site in a headless Chrome for each widget that is due
// (the same ?shot=1 links the Discord bot uses), takes the screenshot at the widget's size, and uploads it.
//
// Security: the list and the uploads are signed with GWCFC_UPLOAD_KEY (a repository secret, never printed). The site
// refuses anything unsigned, so nobody else can read the list or put a picture on someone's home screen. This script
// holds no secret and no app code: it only drives a browser to the public site.

import { createPrivateKey, sign as edSign, createHash } from 'node:crypto';
import { mkdirSync, writeFileSync, existsSync } from 'node:fs';

const SITE = process.env.WIDGET_SITE || 'https://radar.gwcfc.net/';           // a test copy can be named; the jobs use the real site
const ENDPOINT = process.env.WIDGET_ENDPOINT || SITE + 'widget.php';
const SIZES = { small: [340, 340], medium: [720, 340], large: [720, 760] };
const KINDS = ['sounding', 'forecast', 'map', 'view', 'velozcast'];
// kind=view: any view of the app, exactly as someone built it in Settings, Widgets: the same link parameters the
// app itself understands (layers, overlays, radar product, site and tilt, satellite product and region, models,
// every product family, a menu path, the archive moment, the loop length). Only these names pass, each value
// only in plain characters, so nothing but a view of this site can reach the browser.
const VIEW_KEYS = ['lat', 'lon', 'z', 'basemap', 'layers', 'overlays', 'worldradar', 'product', 'prsite', 'satproduct', 'satregion',
  'model', 'modelvar', 'waves', 'air', 'temperature', 'pressure', 'wind', 'spcday', 'spchaz', 'wpcday', 'fwday', 'cpctype', 'menu',
  'tilt', 'prtilt', 'at', 'satat', 'loop', 'speed', 'rm', 'rmregion', 'rmfield', 'globe', 'wpanel', 'scene', 'pitch', 'bearing'];
const VIEW_VAL = /^[A-Za-z0-9_.,:>|+\- ]{1,300}$/;
// A widget's scene (everything on the map, right-click actions included): base64url of its JSON.
const SCENE_VAL = /^[A-Za-z0-9_-]{1,3400}$/;
function parseView(raw) {
  const src = new URLSearchParams(String(raw || '')), out = new URLSearchParams();
  for (const k of VIEW_KEYS) { const v = src.get(k); if (v != null && (k === 'scene' ? SCENE_VAL : VIEW_VAL).test(v)) out.set(k, v); }
  return out.toString();
}
const WORD = /^[a-z0-9][a-z0-9_-]{0,40}$/i, LIST = /^[a-z0-9][a-z0-9_,-]{0,200}$/i;

// A request, checked and tidied: only what is listed here ever reaches the site's address.
function parseRequest(search) {
  const p = new URLSearchParams(search);
  const kind = String(p.get('kind') || '').toLowerCase();
  if (!KINDS.includes(kind)) return { error: 'kind must be one of ' + KINDS.join(', ') };
  const lat = Number(p.get('lat')), lon = Number(p.get('lon'));
  if (p.get('lat') == null || p.get('lon') == null || !Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat) > 90 || Math.abs(lon) > 180) return { error: 'lat and lon are needed, as numbers' };
  const size = SIZES[p.get('size')] ? p.get('size') : 'medium';
  const round = v => Math.round(v * 20) / 20;
  const out = { kind, lat: round(lat), lon: round(lon), size };
  const name = String(p.get('name') || '').replace(/[^\p{L}\p{N} ,.'-]/gu, '').trim().slice(0, 40);
  if (name) out.name = name;
  // The widget maker's look (map style, colour tables, labels...), kept on the site: see lookFor.
  if (/^[0-9a-f]{24}$/.test(String(p.get('look') || ''))) out.look = p.get('look');
  const tz = String(p.get('tz') || '');
  if (/^[A-Za-z]+(\/[A-Za-z0-9_+-]+){0,2}$/.test(tz)) out.tz = tz;
  if (kind === 'forecast') out.part = ['today', 'hours', 'week'].includes(p.get('part')) ? p.get('part') : 'today';
  if (kind === 'view') {
    out.q = parseView(p.get('q'));
    if (!out.q) return { error: 'a view needs q=, the app link parameters' };
  }
  if (kind === 'map') {
    const z = Number(p.get('z'));
    out.z = Number.isFinite(z) ? Math.max(3, Math.min(11, Math.round(z))) : 7;
    for (const k of ['product', 'satproduct', 'model', 'modelvar', 'basemap']) { const v = p.get(k); if (v && WORD.test(v)) out[k] = v; }
    for (const k of ['layers', 'overlays']) { const v = p.get(k); if (v && LIST.test(v)) out[k] = v; }
  }
  return out;
}
// The site link a request stands for: the same ?shot=1 links the Discord bot opens.
function siteUrl(req, site) {
  const q = new URLSearchParams({ shot: '1' });
  const at = req.lat.toFixed(4) + ',' + req.lon.toFixed(4);
  q.set('lat', req.lat.toFixed(4)); q.set('lon', req.lon.toFixed(4));
  if (req.kind === 'sounding') q.set('sounding', at);
  else if (req.kind === 'forecast') { q.set('forecast', at); if (req.name) q.set('fname', req.name); }
  else if (req.kind === 'velozcast') { q.set('velozcast', at); if (req.name) q.set('fname', req.name); }
  else if (req.kind === 'view') {
    const v = new URLSearchParams(req.q);
    if (!v.has('lat')) { v.set('lat', req.lat.toFixed(4)); v.set('lon', req.lon.toFixed(4)); }
    v.forEach((val, k) => q.set(k, val));
    // A model is drawn by the app's own model reader (assets/model_direct.js in the site's service worker, reading
    // NOAA's open data, beside the model builder's runs on Hugging Face), not the old parsing server.
    if (v.get('rm') || v.get('model') || /(^|,)models(,|$)/.test(v.get('layers') || '')) q.set('direct', '1');
  }
  else { q.set('z', String(req.z)); for (const k of ['product', 'satproduct', 'model', 'modelvar', 'basemap', 'layers', 'overlays']) if (req[k]) q.set(k, req[k]); }
  // A map or a loop is a widget: the app puts the GWCFC widget header over it (the title, and the time of the
  // frame on screen), so it looks like every other widget. &wname= is the widget's own title, when it has one.
  if (req.kind === 'view' || req.kind === 'map') { q.set('widget', '1'); if (req.name) q.set('wname', req.name); }
  return site + '?' + q.toString();
}
// The scene's first right-click action, when it is one whose panel is a single picture that fills the widget.
function fullView(q) {
  const m = /(?:^|&)scene=([A-Za-z0-9_-]+)/.exec(q || '');
  if (!m) return false;
  try {
    const sc = JSON.parse(Buffer.from(m[1].replace(/-/g, '+').replace(/_/g, '/'), 'base64').toString('utf8'));
    const a = Array.isArray(sc.actions) && sc.actions[0];
    return !sc.g3d && !!a && ['r3d', 's3d', 'm3d', 'xsection'].includes(a.kind);
  } catch (e) { return false; }
}
function layoutFor(req) {
  const S = req.size, snd = x => '#snd-panel ' + x, fc = x => '#forecast-panel ' + x;
  if (req.kind === 'velozcast') {
    // Its own cards, in the order the panel shows them: the next 2 hours, the sounding, the forecast, then the
    // radar loops (reflectivity, velocity, correlation), the satellite loops and the model loops.
    const vz = n => ({ sel: `#vz-panel .vz-body > .vz-sec:nth-child(${n})`, grow: 1 });
    if (S === 'small') return { dir: 'column', items: [vz(1)] };
    if (S === 'medium') return { dir: 'row', items: [{ ...vz(1), grow: 2 }, vz(4), vz(5)] };
    return { dir: 'column', items: [{ dir: 'row', grow: 1, items: [vz(1), vz(2)] }, { dir: 'row', grow: 1, items: [vz(4), vz(5), vz(7)] }] };
  }
  if (req.kind === 'sounding') {
    if (S === 'small') return { dir: 'column', items: [{ sel: snd('.snd-card'), grow: 3 }, { sel: snd('.snd-quick'), grow: 1 }] };
    // Medium: the chart, and beside it the four numbers as two rows of two (photographed one box at a time, so
    // they can be large enough to read).
    if (S === 'medium') return { dir: 'row', items: [{ sel: snd('.snd-card'), grow: 1 }, { dir: 'column', grow: 1, items: [
      { dir: 'row', grow: 1, items: [{ sel: snd('.snd-q:nth-child(1)'), grow: 1 }, { sel: snd('.snd-q:nth-child(2)'), grow: 1 }] },
      { dir: 'row', grow: 1, items: [{ sel: snd('.snd-q:nth-child(3)'), grow: 1 }, { sel: snd('.snd-q:nth-child(4)'), grow: 1 }] }] }] };
    return { dir: 'column', items: [{ sel: snd('.snd-verdict'), grow: 1 }, { sel: snd('.snd-card'), grow: 9 }, { sel: snd('.snd-quick'), grow: 2 }] };
  }
  if (req.part === 'week') {
    if (S === 'large') return { dir: 'column', items: [{ sel: fc('.fc-current'), grow: 4 }, { sel: fc('.fc-days'), grow: 5 }] };
    // Small: the next four days, one row each, so the words stay big enough to read.
    if (S === 'small') return { dir: 'column', items: [1, 2, 3, 4].map(i => ({ sel: fc(`.fc-days > .fc-day:nth-child(${i})`), grow: 1 })) };
    return { dir: 'column', items: [{ sel: fc('.fc-days'), grow: 1 }] };
  }
  if (req.part === 'hours') {
    if (S === 'small') return { dir: 'column', items: [{ sel: fc('#fc-chart-wrap'), grow: 1, fit: 'left' }] };
    if (S === 'large') return { dir: 'column', items: [{ sel: fc('.fc-current'), grow: 1 }, { sel: fc('.fc-chart-card'), grow: 1 }] };
    return { dir: 'column', items: [{ sel: fc('.fc-chart-card'), grow: 1 }] };
  }
  if (S === 'small') return { dir: 'column', items: [{ sel: fc('.fc-now-top'), grow: 2 }, { sel: fc('#fc-chart-wrap'), grow: 3, fit: 'left' }] };
  if (S === 'large') return { dir: 'column', items: [{ sel: fc('.fc-current'), grow: 1 }, { sel: fc('.fc-chart-card'), grow: 1 }] };
  return { dir: 'column', items: [{ sel: fc('.fc-current'), grow: 1 }] };
}
// Flattens a layout to the parts that have to be photographed.
const layoutParts = lay => lay.items.flatMap(it => it.items ? layoutParts(it) : [it]);
// The page the photographed parts are arranged on: the app's dark background, each part fitted into its share.
// fit: nothing shows the whole part; 'left' or 'top' fills the room from that side and cuts what does not fit.
function composeHtml(lay, pieces) {
  const by = new Map(pieces.map(p => [p.sel, p.src]));
  const cell = it => it.items
    ? `<div class="g" style="flex:${it.grow} 1 0;flex-direction:${it.dir}">${it.items.map(cell).join('')}</div>`
    : (by.has(it.sel) ? `<div class="c" style="flex:${it.grow} 1 0"><img src="${by.get(it.sel)}" style="object-fit:${it.fit ? 'cover;object-position:' + it.fit + ' top' : 'contain'}"></div>` : '');
  return `<!doctype html><meta charset="utf-8"><style>html,body{margin:0;height:100%;background:#0b0b10;overflow:hidden}body,.g{display:flex;gap:6px;min-width:0;min-height:0}body{flex-direction:${lay.dir};padding:8px;box-sizing:border-box}`
    + `.c{position:relative;min-width:0;min-height:0}.c img{position:absolute;inset:0;width:100%;height:100%}</style>${lay.items.map(cell).join('')}`;
}

// -- The browser: the installed Chromium, driven by puppeteer-core, as in the Discord bot ----------------------
const CHROME_CANDIDATES = ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome', '/usr/bin/google-chrome-stable', '/snap/bin/chromium'];
function makeBrowserRenderer(cfg) {
  let browser = null, lastUse = 0, reaper = null;
  const findChrome = () => cfg.chrome || process.env.CHROME_PATH || CHROME_CANDIDATES.find(p => existsSync(p)) || null;
  // Three pictures are made at once, so the browser is started once even when all three ask for it together; a
  // browser that died (out of memory, a crash) is started again by the next picture.
  let launching = null, launchedAt = 0, inflight = 0;
  async function get() {
    lastUse = Date.now();
    // A fresh browser every 20 minutes, between pictures: the site's service worker keeps the app's code it first
    // fetched, so a browser kept for hours went on photographing the site as it was hours before a change.
    if (browser && inflight <= 1 && Date.now() - launchedAt > 20 * 60000) { const old = browser; browser = null; await old.close().catch(() => {}); }
    if (browser && browser.connected !== false) return browser;
    if (launching) return launching;
    launching = launch();
    try { return await launching; } finally { launching = null; }
  }
  async function launch() {
    launchedAt = Date.now();
    let puppeteer;
    try { puppeteer = (await import('puppeteer-core')).default; }
    catch { throw new Error('widget pictures need puppeteer-core: run npm install in services/widget-shots'); }
    const chrome = findChrome();
    if (!chrome) throw new Error('no Chromium found: install one, or set CHROME_PATH');
    browser = await puppeteer.launch({ executablePath: chrome, headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage', '--disable-gpu', ...(cfg.chromeArgs || [])] });
    // The site's service worker, installed once for this browser: the app's model reader lives in it, and it only
    // answers pages it controls, which a fresh browser's first page never is. Every page opened after this one is.
    try {
      const warm = await browser.newPage();
      await warm.goto(cfg.site, { waitUntil: 'domcontentloaded', timeout: 60000 });
      await warm.evaluate(() => new Promise(res => { if (!navigator.serviceWorker) return res(); navigator.serviceWorker.ready.then(res, res); setTimeout(res, 40000); }));
      await warm.close();
    } catch (e) { console.log('service worker warm-up:', String(e.message || e).slice(0, 100)); }
    if (!reaper) { reaper = setInterval(() => { if (browser && Date.now() - lastUse > cfg.idleMs) { browser.close().catch(() => {}); browser = null; } }, 30000); reaper.unref(); }
    return browser;
  }
  async function render(req) {
    // Counted before the browser is asked for, so it is never swapped while another picture is being made with it.
    inflight++;
    try { const b = await get(); return await renderOn(b, req); } finally { inflight--; }
  }
  async function renderOn(b, req) {
    const [w, h] = SIZES[req.size];
    const page = await b.newPage();
    if (req.tz) await page.emulateTimezone(req.tz).catch(() => {});
    // The maker's look: its settings answered to the app in place of this browser's own, for this page only (the
    // pages made side by side share one browser, so nothing is written to its storage).
    const look = req.look ? await lookFor(req.look) : null;
    if (look) await page.evaluateOnNewDocument(keys => {
      const own = Storage.prototype.getItem;
      Storage.prototype.getItem = function (k) { return this === window.localStorage && Object.prototype.hasOwnProperty.call(keys, k) ? keys[k] : own.call(this, k); };
    }, look);
    try {
      if (req.kind === 'view') {
        // Any exact view, at half the widget's size and twice as sharp, so its words come out the size the app
        // shows them on a phone. A loop is filmed frame by frame.
        // A panel widget (a sounding, a meteogram, a 3D view...) is laid out at a computer's size, so the panel fits
        // as it does on a big screen, then shrunk to the widget (the header drawn bigger by the same amount, &wz=).
        // A 3D view or a cross section fills the whole widget whatever size the page is, so it is laid out at the
        // phone's size like a map (its labels then come out big enough to read), not at a computer's.
        const panel = /(^|&)wpanel=1(&|$)/.test(req.q) && !fullView(req.q);
        const W = panel ? Math.max(1000, Math.round(800 * w / h)) : Math.round(w / 2), H = panel ? Math.round(W * h / w) : Math.round(h / 2);
        await page.setViewport({ width: W, height: H, deviceScaleFactor: w / W });
        await page.goto(siteUrl(req, cfg.site) + (panel ? '&wz=' + (W / (w / 2)).toFixed(2) : ''), { waitUntil: 'domcontentloaded', timeout: 45000 });
        await page.waitForFunction(() => document.body.dataset.shotReady === '1', { timeout: /(^|&)wpanel=1(&|$)/.test(req.q) ? 150000 : 90000 }).catch(() => {});
        // Model charts are drawn in the page from NOAA's files: they get longer to settle.
        await page.waitForNetworkIdle({ idleTime: /(^|&)rm=/.test(req.q) ? 3000 : 1500, timeout: /(^|&)rm=/.test(req.q) ? 45000 : 20000 }).catch(() => {});
        if (panel) await page.evaluate(() => window._wgRefill && window._wgRefill()).catch(() => {});
        // A model is drawn once its colour bar is up (on a busy machine that can take a while): without it the picture
        // would be a bare map, so it counts as a failed picture and the last good one is kept.
        const model = /(^|&)rm=/.test(req.q) && !/(^|&)wpanel=1/.test(req.q);
        if (model) await page.waitForFunction(() => { const k = document.getElementById('cscale'); return !!(k && k.classList.contains('shot-keep') && k.offsetHeight); }, { timeout: 45000 }).catch(() => {});
        const out = Buffer.from(await page.screenshot({ type: 'webp', quality: 84 }));
        out.bad = await page.evaluate(m => document.body.dataset.shotBad === '1'
          || (m && !(document.getElementById('cscale') && document.getElementById('cscale').offsetHeight)), model).catch(() => false);
        return out;
      }
      // A wide widget's Sounding is laid out by the app itself: the chart on the left, its four numbers on the right.
      if (req.kind === 'sounding' || req.kind === 'forecast' || req.kind === 'velozcast') {
        // The app's own panel, made the widget's exact shape (the page lays it out at a computer's size, the panel takes
        // the whole space under the GWCFC header, its parts flowing into columns on a wide widget), then shrunk to the
        // widget. It fills the widget with nothing cut and no empty bands. A forecast widget shows its own part.
        const W = Math.max(1000, Math.round(800 * w / h)), H = Math.round(W * h / w);
        await page.setViewport({ width: W, height: H, deviceScaleFactor: w / W });
        const title = req.name || (req.kind === 'sounding' ? 'Sounding' : req.kind === 'velozcast' ? 'Velozcast'
          : req.part === 'week' ? 'The next 7 days' : req.part === 'hours' ? 'The next 48 hours' : 'Forecast');
        const extra = '&widget=1&wpanel=1&wz=' + (W / (w / 2)).toFixed(2) + (req.kind === 'forecast' ? '&wpart=' + req.part : req.kind === 'velozcast' ? '&wpart=vz' + req.size : '') + '&wname=' + encodeURIComponent(title);
        await page.goto(siteUrl(req, cfg.site) + extra, { waitUntil: 'domcontentloaded', timeout: 45000 });
        await page.waitForFunction(() => document.body.dataset.shotReady === '1', { timeout: 150000 }).catch(() => {});
        await page.waitForNetworkIdle({ idleTime: 1500, timeout: 15000 }).catch(() => {});
        // Fitted once more now everything has come in (a busy machine can bring a panel's data late).
        await page.evaluate(() => window._wgRefill && window._wgRefill()).catch(() => {});
        const out = Buffer.from(await page.screenshot({ type: 'webp', quality: 86 }));
        out.bad = await page.evaluate(() => document.body.dataset.shotBad === '1').catch(() => false);
        return out;
      }
      if (req.kind === 'velozcast') {
        // The whole Velozcast panel, fitted into the widget.
        await page.setViewport({ width: 1100, height: 1500, deviceScaleFactor: 1.5 });
        await page.goto(siteUrl(req, cfg.site), { waitUntil: 'domcontentloaded', timeout: 45000 });
        await page.waitForFunction(() => document.body.dataset.velozcastReady === '1', { timeout: 60000 }).catch(() => {});
        const lay = layoutFor(req), pieces = [];
        for (const it of layoutParts(lay)) {
          const el = await page.$(it.sel);
          if (el) pieces.push({ ...it, src: 'data:image/png;base64,' + Buffer.from(await el.screenshot({ type: 'png' })).toString('base64') });
        }
        if (!pieces.length) throw new Error('the Velozcast panel did not appear');
        await page.setViewport({ width: w, height: h, deviceScaleFactor: 1 });
        await page.setContent(composeHtml(lay, pieces), { waitUntil: 'load' });
        return Buffer.from(await page.screenshot({ type: 'webp', quality: 86 }));
      }
      if (req.kind === 'map') {
        // The map is photographed at the widget's own shape, once its layers have stopped loading: at half the size
        // and twice as sharp, like every other map widget, so its header and city names are the same size.
        await page.setViewport({ width: Math.round(w / 2), height: Math.round(h / 2), deviceScaleFactor: 2 });
        await page.goto(siteUrl(req, cfg.site), { waitUntil: 'domcontentloaded', timeout: 45000 });
        await page.waitForFunction(() => document.body.dataset.shotReady === '1', { timeout: 50000 }).catch(() => {});
        await page.waitForNetworkIdle({ idleTime: 1500, timeout: 15000 }).catch(() => {});
        return Buffer.from(await page.screenshot({ type: 'webp', quality: 84 }));
      }
      // A panel is taller than any widget, so its own parts are photographed one by one (twice as sharp as the
      // screen) and laid side by side or stacked in the widget's shape. Nothing is redrawn: every pixel is the app's.
      await page.setViewport({ width: 900, height: 1300, deviceScaleFactor: 2 });
      await page.goto(siteUrl(req, cfg.site), { waitUntil: 'domcontentloaded', timeout: 45000 });
      const flag = req.kind === 'sounding' ? 'soundingReady' : 'forecastReady';
      await page.waitForFunction(f => document.body.dataset[f] === '1', { timeout: 50000 }, flag).catch(() => {});
      // A small widget is about the width of a phone's panel: the forecast is photographed at that width, so its
      // rows reflow the way they do on a phone instead of being shrunk until they cannot be read.
      if (req.kind === 'forecast' && req.size === 'small') await page.evaluate(() => { const fp = document.getElementById('forecast-panel'); if (fp) fp.style.width = '330px'; }).catch(() => {});
      await new Promise(r => setTimeout(r, 400));
      const lay = layoutFor(req), pieces = [];
      for (const it of layoutParts(lay)) {
        const el = await page.$(it.sel);
        if (!el) continue;
        pieces.push({ ...it, src: 'data:image/png;base64,' + Buffer.from(await el.screenshot({ type: 'png' })).toString('base64') });
      }
      if (!pieces.length) throw new Error('the ' + req.kind + ' panel did not appear');
      await page.setViewport({ width: w, height: h, deviceScaleFactor: 1 });
      await page.setContent(composeHtml(lay, pieces), { waitUntil: 'load' });
      return Buffer.from(await page.screenshot({ type: 'webp', quality: 86 }));
    } finally { await page.close().catch(() => {}); lastUse = Date.now(); }
  }
  render.close = async () => { if (reaper) clearInterval(reaper); if (browser) await browser.close().catch(() => {}); browser = null; };
  return render;
}

// A loop, filmed: every frame the play bar has (up to 30), each photographed once it has drawn, made into an
// animated picture. Its FIRST frame is the newest, because a home screen that cannot animate shows only the first

// Every request to the site has a time limit: one that never answers (a stalled connection) used to hold the
// whole job, so no widget was made again until the job ran out hours later.
const fetchT = (url, opts = {}, ms = 30000) => fetch(url, { ...opts, signal: AbortSignal.timeout(ms) });

// A look, fetched once and kept for the job (they never change: their name is a hash of them).
const _looks = new Map();
async function lookFor(id) {
  if (!_looks.has(id)) _looks.set(id, fetchT(ENDPOINT + '?look=' + id).then(r => r.ok ? r.json() : null).then(j => (j && j.keys && typeof j.keys === 'object' ? j.keys : null)).catch(() => null));
  return _looks.get(id);
}

// -- Signed talk with the site ------------------------------------------------------------------------------------------
// The builders' private Ed25519 key (PEM). The site holds only the public half.
function loadKey() {
  const raw = String(process.env.GWCFC_UPLOAD_KEY || '').trim();
  if (!raw) return null;
  try { return createPrivateKey(raw.includes('-----') ? raw : `-----BEGIN PRIVATE KEY-----\n${raw}\n-----END PRIVATE KEY-----`); }
  catch { throw new Error('GWCFC_UPLOAD_KEY is not a private key'); }
}
function signedHeaders(key, what) {
  const ts = String(Math.floor(Date.now() / 1000));
  const sig = edSign(null, Buffer.from('gwcfc-widgets-v1\n' + what + '\n' + ts), key).toString('base64');
  return { 'X-GWCFC-Ts': ts, 'X-GWCFC-Sig': sig, 'User-Agent': 'gwcfc-widget-builder' };
}
async function wanted(key) {
  const r = await fetchT(ENDPOINT + '?wanted=1', { headers: signedHeaders(key, 'wanted') });
  if (!r.ok) throw new Error('the list: HTTP ' + r.status + ' ' + (await r.text()).slice(0, 120));
  return (await r.json()).widgets || [];
}
async function upload(key, k, buf) {
  const sha = createHash('sha256').update(buf).digest('hex');
  for (let n = 0; n < 3; n++) {
    try {
      const r = await fetchT(ENDPOINT + '?put=' + k, { method: 'POST', body: buf, headers: { ...signedHeaders(key, 'put\n' + k + '\n' + sha), 'Content-Type': 'application/octet-stream' } });
      if (r.ok) return true;
      const t = (await r.text()).slice(0, 120);
      if ([400, 403, 409, 413].includes(r.status)) throw new Error('HTTP ' + r.status + ' ' + t);
    } catch (e) { if (/HTTP 4/.test(String(e.message))) throw e; }
    await new Promise(r => setTimeout(r, 3000 * (n + 1)));
  }
  throw new Error('upload failed');
}

// -- Round and round -------------------------------------------------------------------------------------------------
// A picture is made again once it is 10 minutes old (a sounding 25): about as often as a phone refreshes a widget.
// The ones asked for most recently come first, so a widget someone just made shows up soonest.
const AT_ONCE = Math.max(1, Math.min(4, Number(process.env.WIDGET_AT_ONCE) || 3));
// The heavy pictures (a panel laid out at a computer's size, a scene with right-click actions, a 3D view) are made
// one at a time: three side by side starve each other of the machine, their data comes in late and the panel misses
// its picture. The plain map pictures still go side by side with them.
const isHeavy = req => ['sounding', 'forecast', 'velozcast'].includes(req.kind) || (req.kind === 'view' && /(^|&)(scene|wpanel)=/.test(req.q || ''));
let _heavy = Promise.resolve();
async function oneHeavy(fn) {
  const before = _heavy; let done; _heavy = new Promise(r => { done = r; });
  await before;
  try { return await fn(); } finally { done(); }
}
const dueAfter = req => (/kind=sounding/.test(req) ? 25 : 10) * 60;
const log = (...a) => console.log(new Date().toISOString().slice(11, 19), ...a);

// A widget whose last try showed a "could not load" message waits 10 minutes before the next try, so a weather
// service that turned it away is not asked again and again.
const retryAt = new Map();
async function main() {
  const args = process.argv.slice(2), opt = k => args.includes('--' + k);
  const minutes = Number(args[args.indexOf('--minutes') + 1]) || 330, until = Date.now() + minutes * 60000;
  const dry = opt('dry'), once = opt('once');
  const key = loadKey();
  if (!key && !dry) { log('No GWCFC_UPLOAD_KEY: nothing to do. Add the secret to this repository.'); return; }
  const render = makeBrowserRenderer({ site: SITE, chrome: process.env.CHROME_PATH || '', chromeArgs: [], idleMs: 10 * 60000 });
  let made = 0, failed = 0;
  try {
    do {
      let list = [];
      try { list = key ? await wanted(key) : []; } catch (e) { log('could not read the list:', e.message); await new Promise(r => setTimeout(r, 20000)); }
      const now = Math.floor(Date.now() / 1000);
      const due = list.filter(w => now - (w.made || 0) >= dueAfter(w.req) && !((retryAt.get(w.key) || 0) > Date.now())).sort((a, b) => (a.made ? 1 : 0) - (b.made ? 1 : 0) || b.asked - a.asked);
      if (due.length) log(`${list.length} widgets, ${due.length} due`);
      // AT_ONCE pages at a time: most of a picture's time is the page waiting for its data, so three side by side
      // make three times as many pictures on GitHub's four cores, and a hundred widgets still come round every
      // ten minutes or so.
      const queue = due.slice();
      const one = async () => {
        for (let w = queue.shift(); w; w = queue.shift()) {
          if (Date.now() > until) return;
          const req = parseRequest('?' + w.req);
          if (req.error) { log('skipped', w.key, req.error); continue; }
          const t0 = Date.now();
          try {
            const buf = isHeavy(req) ? await oneHeavy(() => render(req)) : await render(req);
            // The page showed one of the app's "could not load" messages (a weather service turned it away for a
            // moment): the widget keeps its last good picture, and this one is tried again next round.
            if (buf.bad && w.made) { retryAt.set(w.key, Date.now() + 10 * 60000); log('kept the last good picture', w.key, req.kind); continue; }
            if (dry) { mkdirSync('out', { recursive: true }); writeFileSync(`out/${w.key}.webp`, buf); }
            else await upload(key, w.key, buf);
            made++; log('made', w.key, req.kind, req.size, ((Date.now() - t0) / 1000).toFixed(0) + 's', buf.length + ' bytes');
          } catch (e) { failed++; log('failed', w.key, req.kind, String(e.message || e).slice(0, 160)); }
        }
      };
      await Promise.all(Array.from({ length: AT_ONCE }, one));
      if (once) break;
      if (!due.length) await new Promise(r => setTimeout(r, 30000));
    } while (Date.now() < until);
  } finally { await render.close(); }
  log(`done: ${made} pictures made, ${failed} failed`);
}
main().catch(e => { console.error(e.message); process.exit(1); });
