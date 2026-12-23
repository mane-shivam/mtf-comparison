/* End-to-end tests: the built site against a fake GitHub (contents API, Actions runs, quick sync) with
   encrypted broker snapshots in the real format. Run with `npm run e2e`. Screenshots land in e2e/.shots.

   Each scenario starts from a clean browser profile, so localStorage, the fake repo and the fake runs
   are its own. Prices come from a fixture market.json, so every number on screen is predictable. */

const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const { execSync } = require('node:child_process');
const { webcrypto } = require('node:crypto');

const ROOT = path.resolve(__dirname, '..');
const SITE = path.join(__dirname, '.site');
const SHOTS = path.join(__dirname, '.shots');
const BASE = '/mtf/';
const PASS = 'correct horse battery staple';
const REPO = 'test/mtf';
// The pages run at 11:00 IST on the latest weekday (a trading session in progress), in IST, so "today",
// buy dates and the day's P&L come out the same whenever the suite runs.
const NOW = (() => {
  const d = new Date();
  d.setUTCHours(5, 30, 0, 0); // 11:00 IST
  if (d > Date.now()) d.setUTCDate(d.getUTCDate() - 1);
  while ([0, 6].includes(d.getUTCDay())) d.setUTCDate(d.getUTCDate() - 1);
  return d.getTime();
})();
const START = Date.now();
const clock = () => NOW + (Date.now() - START); // the suite's time: pages and the fake GitHub share it
const TODAY = new Date(NOW).toISOString().slice(0, 10);
const daysAgo = (n) => new Date(NOW - n * 864e5).toISOString().slice(0, 10);
// MTF rates as the site has them: Kotak 9.69% to 30 Nov 2026, 9.99% from 1 Dec; Rupeezy 10.99%.
const rateOn = (b, day) => (b === 'kotak' ? (day >= '2026-12-01' ? 9.99 : 9.69) : 10.99);
// Sum of each charged day's rate, from the day after buying to today: interest = funded x this / 36500.
const rateDays = (b, buyDate) => {
  let t = 0;
  for (let d = Date.parse(buyDate) + 864e5; d <= Date.parse(TODAY); d += 864e5) t += rateOn(b, new Date(d).toISOString().slice(0, 10));
  return t;
};

/* ---------- build and serve ---------- */

function build() {
  fs.rmSync(SITE, { recursive: true, force: true });
  execSync(`npx vite build --base ${BASE} --outDir ${path.join(SITE, 'mtf')} --emptyOutDir`, {
    cwd: ROOT, stdio: 'pipe',
    env: { ...process.env, VITE_GITHUB_REPO: REPO, VITE_REFRESH_MODE: 'github', VITE_GITHUB_REF: 'main' },
  });
}

function serve() {
  const types = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml' };
  const server = http.createServer((req, res) => {
    let p = decodeURIComponent(new URL(req.url, 'http://x').pathname);
    if (p.endsWith('/')) p += 'index.html';
    const file = path.join(SITE, p);
    if (!file.startsWith(SITE) || !fs.existsSync(file)) { res.writeHead(404); return res.end(); }
    res.writeHead(200, { 'content-type': types[path.extname(file)] || 'application/octet-stream' });
    fs.createReadStream(file).pipe(res);
  });
  return new Promise((r) => server.listen(0, () => r(server)));
}

/* ---------- the encrypted file format the site and scripts use ---------- */

async function encrypt(payload) {
  const enc = new TextEncoder();
  const salt = webcrypto.getRandomValues(new Uint8Array(16));
  const iv = webcrypto.getRandomValues(new Uint8Array(12));
  const base = await webcrypto.subtle.importKey('raw', enc.encode(PASS), 'PBKDF2', false, ['deriveKey']);
  const key = await webcrypto.subtle.deriveKey({ name: 'PBKDF2', hash: 'SHA-256', salt, iterations: 200000 }, base,
    { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
  const data = new Uint8Array(await webcrypto.subtle.encrypt({ name: 'AES-GCM', iv }, key, enc.encode(JSON.stringify(payload))));
  const b = (x) => Buffer.from(x).toString('base64');
  return JSON.stringify({ v: 1, kdf: 'PBKDF2-SHA256', iter: 200000, salt: b(salt), iv: b(iv), data: b(data) });
}

/* ---------- fixtures ---------- */

const MTF = JSON.parse(fs.readFileSync(path.join(ROOT, 'public/data/mtf.json'), 'utf8'));
const lev = (sym, b) => MTF.find((s) => s.symbol === sym)?.[b]?.lev;
for (const [s, b] of [['CDSL', 'kotak'], ['NUVAMA', 'kotak'], ['ENTERO', 'rupeezy'], ['ANANDRATHI', 'rupeezy']]) {
  assert.ok(lev(s, b) > 1, `fixture needs ${s} funded at ${b}`);
}

const PRICES = { CDSL: 1500, NUVAMA: 1900, ENTERO: 2100, ANANDRATHI: 3000, AARTIPHARM: 950 };
function marketFile(prices = PRICES) {
  const real = JSON.parse(fs.readFileSync(path.join(ROOT, 'public/data/market.json'), 'utf8'));
  const p = {};
  for (const [sym, px] of Object.entries(prices)) {
    p[sym] = { p: px, prev: px * 0.99, chg: 1, dayHi: px, dayLo: px, hi52: px * 1.5, lo52: px * 0.5, vol: 1, avgVol: 1, date: TODAY, t: 0, closes: [] };
  }
  return JSON.stringify({ ...real, prices: p });
}

// Broker snapshot as scripts/brokers.py writes it (raw responses, encrypted).
// fills: the sync's 45-day fill log per broker, as [sym, side, qty, price, day]; today's Kotak trades join it.
function snapshot({ kotak = [], rupeezy = [], kotakTrades = null, at = new Date(clock()).toISOString(), rupeezyOk = true, rupeezyFree = -5000, fills = {} } = {}) {
  const log = (b, rows) => rows.map(([sym, side, qty, px, d = TODAY], i) => ({ id: `${b[0]}:${sym}:${side}:${d}:${i}`, d, sym, side, qty, px }));
  const kFills = [...log('kotak', fills.kotak || []), ...log('kotakToday', (kotakTrades || []).map(([sym, side, qty, px]) => [sym, side, qty, px]))];
  const trades = kotakTrades
    ? { trades: { stat: 'Ok', stCode: 200, data: kotakTrades.map(([sym, side, qty, px]) => ({ trdSym: `${sym}-EQ`, sym, trnsTp: side, fldQty: qty, avgPrc: String(px), exSeg: 'nse_cm', prod: 'MTF', flDt: TODAY })) } }
    : { _errors: { limits: 'bridge API error out', trades: 'no trades' } };
  return {
    at,
    brokers: {
      kotak: { ok: true, at, fills: kFills, raw: { holdings: { data: kotak.map(([symbol, quantity, averagePrice]) => ({ symbol, displaySymbol: `${symbol}-EQ`, quantity, averagePrice, exchangeSegment: 'nse_cm', closingPrice: PRICES[symbol] })) }, ...trades } },
      rupeezy: rupeezyOk
        ? { ok: true, at, fills: log('rupeezy', fills.rupeezy || []), raw: { positions: { status: 'success', data: { net: rupeezy.map(([symbol, quantity, average_price]) => ({ symbol, exchange: 'NSE_EQ', expiry_date: '1970-01-01', option_type: 'XX', product: 'MTF', quantity, average_price, overnight_average_price: average_price })), day: [] } }, funds: { nse: { net_available: rupeezyFree, funds_transferred: 0 } } } }
        : { ok: false, at: null, error: 'Rupeezy: not signed in. Tap Connect Rupeezy on the site' },
    },
  };
}

/* ---------- fake GitHub ---------- */

class FakeGitHub {
  constructor() { this.files = {}; this.sha = 0; this.runs = { 'brokers.yml': [], 'refresh.yml': [] }; this.dispatches = []; this.onQuickSync = null; this.syncMs = 2500; this.jobs = {}; this.annotations = {}; this.badTokens = new Set(); }
  put(p, text) { this.files[p] = { text, sha: `s${++this.sha}` }; }
  async attach(ctx) {
    const H = { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': 'GET,PUT,POST,DELETE' };
    const json = (r, status, body) => r.fulfill({ status, headers: H, contentType: 'application/json', body: JSON.stringify(body) });
    await ctx.route('https://raw.githubusercontent.com/**', (r) => {
      const p = new URL(r.request().url()).pathname.split('/').slice(4).join('/');
      const f = this.files[p];
      return f ? r.fulfill({ status: 200, headers: H, contentType: 'application/json', body: f.text }) : r.fulfill({ status: 404, headers: H, body: '' });
    });
    await ctx.route('https://api.github.com/**', async (r) => {
      const q = r.request(); const u = new URL(q.url()); const m = q.method();
      if (m === 'OPTIONS') return r.fulfill({ status: 204, headers: H });
      // An expired or revoked token: GitHub answers 401 to everything sent with it.
      if (this.badTokens.has((q.headers().authorization || '').replace('Bearer ', ''))) return json(r, 401, { message: 'Bad credentials' });
      if (/^\/repos\/[^/]+\/[^/]+$/.test(u.pathname)) return json(r, 200, { full_name: 'x/y' });
      const contents = u.pathname.match(/\/contents\/(.+)$/);
      if (contents) {
        const p = decodeURIComponent(contents[1]);
        if (m === 'GET') {
          const f = this.files[p];
          if (!f) return json(r, 404, {});
          if ((q.headers().accept || '').includes('raw')) return r.fulfill({ status: 200, headers: H, contentType: 'application/json', body: f.text });
          return json(r, 200, { sha: f.sha, content: Buffer.from(f.text).toString('base64') });
        }
        if (m === 'PUT') {
          const body = JSON.parse(q.postData());
          const f = this.files[p];
          if (f && body.sha !== f.sha) return json(r, 409, {});
          this.put(p, Buffer.from(body.content, 'base64').toString());
          return json(r, 200, { content: { sha: this.files[p].sha } });
        }
      }
      const jobs = u.pathname.match(/\/actions\/runs\/(\d+)\/jobs$/);
      if (jobs) return json(r, 200, { jobs: this.jobs[jobs[1]] || [] });
      const notes = u.pathname.match(/\/check-runs\/(\d+)\/annotations$/);
      if (notes) return json(r, 200, this.annotations[notes[1]] || []);
      const runs = u.pathname.match(/workflows\/([\w.]+)\/(runs|dispatches)$/);
      if (runs) {
        const wf = runs[1];
        if (runs[2] === 'runs') return json(r, 200, { workflow_runs: [...(this.runs[wf] || [])].reverse() });
        this.dispatches.push(wf);
        const run = { status: 'in_progress', conclusion: null, created_at: new Date(clock()).toISOString(), run_started_at: new Date(clock()).toISOString(), html_url: 'https://x' };
        (this.runs[wf] ||= []).push(run);
        setTimeout(async () => { if (wf === 'brokers.yml' && this.onQuickSync) await this.onQuickSync(this); Object.assign(run, { status: 'completed', conclusion: 'success' }); }, this.syncMs);
        return r.fulfill({ status: 204, headers: H });
      }
      return json(r, 404, {});
    });
  }
}

/* ---------- harness ---------- */

let browser, origin;
const results = [];
const errorsOf = new WeakMap();

async function page({ width = 390, height = 860, storage = {}, gh, market = marketFile() } = {}) {
  const ctx = await browser.newContext({ viewport: { width, height }, deviceScaleFactor: 1, acceptDownloads: true, timezoneId: 'Asia/Kolkata' });
  await ctx.clock.install({ time: clock() });
  await gh.attach(ctx);
  await ctx.route(`**${BASE}data/market.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: market }));
  // No news unless a scenario serves its own: the live file changes every 15 minutes.
  await ctx.route(`**${BASE}data/news.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: '{"stocks":{}}' }));
  await ctx.addInitScript((s) => {
    if (sessionStorage.getItem('seeded')) return;
    sessionStorage.setItem('seeded', '1');
    for (const [k, v] of Object.entries(s)) localStorage.setItem(k, JSON.stringify(v));
  }, { 'mtf.ghToken': 'tok', 'mtf.posPass': PASS, 'mtf.view': 'positions', ...storage });
  const p = await ctx.newPage();
  const errs = [];
  p.on('pageerror', (e) => errs.push(e.message));
  p.on('console', (m) => { if (m.type() === 'error' && !/Failed to load resource/.test(m.text())) errs.push(m.text()); });
  p.on('dialog', (d) => d.accept(p.nextPrompt ?? undefined));
  errorsOf.set(p, errs);
  return p;
}

const positions = (p) => p.evaluate(() => JSON.parse(localStorage.getItem('mtf.positions') || '[]'));
const closed = (p) => p.evaluate(() => JSON.parse(localStorage.getItem('mtf.closed') || '[]'));
const text = (p, sel) => p.$eval(sel, (e) => e.innerText.replace(/\s+/g, ' ').trim());
async function settle(p, ms = 1500) { await p.waitForTimeout(ms); }
async function noOverflow(p) {
  const [sw, w] = await p.evaluate(() => [document.documentElement.scrollWidth, window.innerWidth]);
  assert.ok(sw <= w + 1, `page scrolls sideways: ${sw}px content in ${w}px window`);
}
async function shot(p, name) { fs.mkdirSync(SHOTS, { recursive: true }); await p.screenshot({ path: path.join(SHOTS, `${name}.png`), fullPage: true }); }

async function scenario(name, fn) {
  const t = Date.now();
  try {
    await fn();
    results.push([name, 'ok', Date.now() - t]);
    console.log(`  ✓ ${name} (${Date.now() - t} ms)`);
  } catch (e) {
    results.push([name, 'FAIL', Date.now() - t, e]);
    console.log(`  ✗ ${name}\n    ${String(e.stack || e).split('\n').slice(0, 4).join('\n    ')}`);
  }
}

/* ---------- scenarios ---------- */

const MANUAL = [
  { id: 'c', sym: 'CDSL', broker: 'kotak', qty: 300, price: 1300, date: daysAgo(20), lev: 4 },
  { id: 'e', sym: 'ENTERO', broker: 'rupeezy', qty: 100, price: 2000, date: daysAgo(10), lev: 2.89 },
];

async function seededSync() {
  const gh = new FakeGitHub();
  gh.put('data/pins.json', JSON.stringify({ pins: ['CDSL', 'ENTERO'] }));
  gh.put('data/broker.enc.json', await encrypt(snapshot({
    kotak: [['CDSL', 300, 1302]], // settled shares; NUVAMA was bought today (trade book), from spare margin
    kotakTrades: [['NUVAMA', 'B', 50, 1900]],
    rupeezy: [['ENTERO', 100, 2000], ['ANANDRATHI', 20, 3000]],
  })));
  return gh;
}

async function run() {
  console.log('Building…');
  build();
  const server = await serve();
  origin = `http://localhost:${server.address().port}`;
  browser = await chromium.launch();
  const url = `${origin}${BASE}`;
  console.log('Running scenarios');

  await scenario('broker sync adds new buys, paid from spare margin first', async () => {
    const gh = await seededSync();
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 4000);
    const list = await positions(p);
    const nuv = list.find((x) => x.sym === 'NUVAMA');
    const ana = list.find((x) => x.sym === 'ANANDRATHI');
    assert.ok(nuv && ana, `new buys added: ${list.map((x) => x.sym)}`);
    assert.equal(nuv.src, 'broker');
    const margin = (x) => (x.qty * x.price) / x.lev;
    // CDSL is up ₹60,000 at 4x: its spare covers NUVAMA's whole margin, so no new money.
    assert.equal(nuv.cash, 0, `NUVAMA cash ${nuv.cash}`);
    // Rupeezy's own figure after the buy is ₹5,000 short and nothing was added today: the spare before it
    // covered all but ₹5,000 of ANANDRATHI's margin, so ₹5,000 is new money.
    assert.equal(ana.cash, 5000, `ANANDRATHI cash ${ana.cash} of ${margin(ana)}`);
    // Unchanged lots keep your date, price and leverage.
    assert.deepEqual(list.find((x) => x.sym === 'CDSL'), MANUAL[0]);
    const row = await text(p, '.hr[data-open-pos="NUVAMA"]');
    assert.match(row, /^NUVAMA/);
    // The leverage is Kotak's live one (public/data/mtf.json), shown to one decimal.
    assert.match(row, new RegExp(`Kotak ${String(Math.round(lev('NUVAMA', 'kotak') * 10 + 1e-9) / 10)}×, 50 at ₹1,900`));
    // Your money: Kotak from the lots (no Kotak figure in this sync); Rupeezy from its own figure:
    // equity (margin needed − ₹5,000) − unrealised gain + interest so far.
    const pct = (sym) => { const r = MTF.find((x) => x.symbol === sym).rupeezy; return r.ownPct ?? 100 / r.lev; };
    const need = 100 * 2100 * pct('ENTERO') / 100 + 20 * 3000 * pct('ANANDRATHI') / 100;
    const entInt = (200000 - 200000 / 2.89) * 10.99 * 10 / 36500;
    const cash = margin(MANUAL[0]) + (need - 5000 - 10000 + entInt);
    const lakh = (x) => `₹${(x / 1e5).toFixed(2)}L`;
    // Today and Total P&L: % on total and % on your money, each on its own line.
    const lines = await p.$$eval('.hero-stat', (els) => els.map((el) => {
      const sm = [...el.querySelectorAll('small')];
      return { text: sm.map((x) => x.textContent), stacked: sm.length === 2 && sm[1].getBoundingClientRect().top >= sm[0].getBoundingClientRect().bottom - 1 };
    }));
    assert.equal(lines.length, 2);
    for (const l of lines) {
      assert.ok(l.stacked, `stacked: ${l.text}`);
      assert.match(l.text[0], /on total$/);
      assert.match(l.text[1], /on your money$/);
    }
    const hero = await text(p, '.hero-sub');
    assert.ok(hero.includes(`${lakh(cash)} your money in the accounts`), `hero shows your money ${lakh(cash)}: "${hero}"`);
    await shot(p, 'positions-phone');
    // Tapping a holding opens its detail card, which explains how it was paid for.
    await p.click('.hr[data-open-pos="NUVAMA"]');
    await p.waitForSelector('.sheet .pr');
    const card = await text(p, '.sheet .pr');
    assert.match(card, /bought with spare margin/);
    assert.match(card, /from spare margin/);
    await p.keyboard.press('Escape');
    await noOverflow(p);
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('spare margin drops by the new lot margin, never rises', async () => {
    const gh = await seededSync();
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.psMore': true } });
    await p.goto(url);
    await p.waitForSelector('.accts');
    await settle(p, 4000);
    // Collapsed by default: name and spare only.
    const acct = await text(p, '[data-acct-card="kotak"]');
    assert.match(acct, /^Kotak Neo ₹[\d,]+ spare$/);
    assert.equal(await p.getAttribute('[data-acct-toggle="kotak"]', 'aria-expanded'), 'false');
    const box = async (b) => p.$eval(`[data-acct-card="${b}"]`, (el) => el.getBoundingClientRect().height);
    assert.ok(await box('kotak') < 110, `collapsed card is short: ${await box('kotak')}px`);
    // Spare before NUVAMA: CDSL equity (cash 97,500 + gain 60,000 - interest) - its margin on 4,50,000.
    // NUVAMA was bought with spare (no cash), so the spare falls by exactly its margin on 95,000.
    const spare = Number(acct.match(/₹([\d,]+) spare/)[1].replace(/,/g, ''));
    const nuvMargin = 50 * 1900 / lev('NUVAMA', 'kotak');
    const interest = (390000 - 97500) * rateDays('kotak', MANUAL[0].date) / 36500; // on the broker's loan at purchase
    const before = 97500 + 60000 - interest - 450000 / lev('CDSL', 'kotak');
    assert.ok(Math.abs(spare - (before - nuvMargin)) < 50, `spare ₹${spare}, expected ${Math.round(before - nuvMargin)} (${Math.round(before)} before, minus ${Math.round(nuvMargin)})`);
    // Rupeezy's own figure is the spare, whatever the lots imply.
    await p.click('[data-acct-toggle="rupeezy"]');
    assert.match(await text(p, '[data-acct-card="rupeezy"]'), /^Rupeezy ₹5,000 short Add funds or sell to cover it.*Rupeezy's own figure, .*: ₹5,000 short\. Synced /);
    // Opening stays opened after a reload; Kotak stays collapsed.
    await p.reload();
    await p.waitForSelector('.accts');
    await settle(p, 3000);
    assert.equal(await p.getAttribute('[data-acct-toggle="rupeezy"]', 'aria-expanded'), 'true');
    assert.match(await text(p, '[data-acct-card="kotak"]'), /^Kotak Neo ₹[\d,]+ spare$/);
    await p.click('[data-acct-card="rupeezy"] [data-acct]');
    assert.match(await text(p, '#popover'), /Broker's free margin −₹5,000.*Your lots alone imply −?₹[\d,]+ .*The broker's figure is used/);
    await p.keyboard.press('Escape');
    await p.click('[data-acct-toggle="kotak"]');
    await p.click('[data-acct-card="kotak"] [data-acct]');
    assert.match(await text(p, '#popover'), /Kotak Neo account.*Synced.*How margin is counted/);
    await p.context().close();
  });

  await scenario('a sale is booked only from the broker sell fill, never because the holdings list shrank', async () => {
    const gh = await seededSync();
    let n = 0;
    gh.onQuickSync = async (g) => {
      n += 1;
      g.put('data/broker.enc.json', await encrypt(snapshot({
        kotak: [['CDSL', 180, 1302]], kotakTrades: [['NUVAMA', 'B', 50, 1900]], // 120 CDSL fewer
        rupeezy: [['ENTERO', 100, 2000], ['ANANDRATHI', 20, 3000]],
        // Second sync: the fill log now has yesterday's CDSL sell.
        fills: n >= 2 ? { kotak: [['CDSL', 'S', 120, 1515.5, daysAgo(1)]] } : {},
        at: new Date(clock() + n * 1000).toISOString(),
      })));
      g.put('public/data/market.json', marketFile({ ...PRICES, CDSL: 1520 }));
    };
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3500);
    await p.click('#refresh');
    await p.waitForFunction(() => /Updated/.test(document.querySelector('#refresh').textContent), null, { timeout: 30000 });
    assert.equal(gh.dispatches.filter((w) => w === 'brokers.yml').length, 1, 'Refresh starts the quick sync');
    // Fewer shares and no sell fill: not a sale. The card lists the difference and offers Record sale.
    assert.equal((await positions(p)).find((x) => x.sym === 'CDSL').qty, 300, 'no sell fill: no sale');
    assert.equal((await closed(p)).length, 0);
    assert.match(await text(p, '[data-acct-card="kotak"]'), /1 stock differ from Kotak/);
    await p.click('[data-acct-toggle="kotak"]');
    assert.match(await text(p, '[data-acct-card="kotak"] .acct-check'), /CDSL Kotak: 180 at ₹1,302; here: 300 at ₹1,300 Record sale/);
    for (const r of gh.runs['brokers.yml']) r.created_at = new Date(Date.parse(r.created_at) - 70000).toISOString();
    await p.evaluate(() => localStorage.setItem('mtf.lastRefresh', String(Date.now() - 70000)));
    await p.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
    await p.waitForTimeout(1500);
    await p.click('#refresh');
    await p.waitForFunction(() => /Updated/.test(document.querySelector('#refresh').textContent), null, { timeout: 30000 });
    // The sell fill arrives: booked at its exact price and day.
    assert.equal((await positions(p)).find((x) => x.sym === 'CDSL').qty, 180, 'sell fill: sale booked');
    const c = await closed(p);
    assert.equal(c.length, 1);
    assert.deepEqual([c[0].qty, c[0].sell, c[0].sellDate, !!c[0].est], [120, 1515.5, daysAgo(1), false]);
    // A third sync with the same log books nothing twice.
    for (const r of gh.runs['brokers.yml']) r.created_at = new Date(Date.parse(r.created_at) - 70000).toISOString();
    await p.evaluate(() => localStorage.setItem('mtf.lastRefresh', String(Date.now() - 70000)));
    await p.click('#refresh');
    await p.waitForFunction(() => /Updated/.test(document.querySelector('#refresh').textContent), null, { timeout: 30000 });
    assert.equal((await closed(p)).length, 1, 'a fill is never used twice');
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('closed trades repaired: a stock missing for a day was booked as sold and re-added', async () => {
    const t0 = Date.parse(`${daysAgo(3)}T15:00:00+05:30`);
    const sale = { id: `${t0.toString(36)}aaaa`, sym: 'CDSL', broker: 'kotak', qty: 300, buy: 1300, sell: 1480, buyDate: daysAgo(20), sellDate: daysAgo(4), lev: 4, charges: 900, interest: 1500, pnl: 51600, own: 97500, est: true };
    const real = { ...sale, id: `${(t0 - 864e5).toString(36)}bbbb`, sym: 'BSE', qty: 10, buy: 3000, sell: 3100, pnl: 900, own: 7500 };
    const readded = { id: `${(t0 + 864e5).toString(36)}cccc`, sym: 'CDSL', broker: 'kotak', qty: 300, price: 1302, date: daysAgo(2), lev: 4, src: 'broker', cash: 0 };
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]] })));
    const p = await page({ gh, storage: { 'mtf.positions': [readded, MANUAL[1]], 'mtf.closed': [sale, real] } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3500);
    const cdsl = (await positions(p)).filter((x) => x.sym === 'CDSL');
    assert.equal(cdsl.length, 1);
    assert.deepEqual([cdsl[0].price, cdsl[0].date, cdsl[0].cash], [1300, daysAgo(20), 97500], 'original lot restored');
    assert.deepEqual((await closed(p)).map((x) => x.sym), ['BSE'], 'only the fake sale removed');
    await p.context().close();
  });

  await scenario('Rupeezy futures are not holdings: a SUNPHARMA futures lot added by the old sync is removed', async () => {
    const snap = snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]] });
    // Rupeezy lists the future under the stock's name, with an expiry and the F&O exchange.
    snap.brokers.rupeezy.raw.positions.data.net.push({ symbol: 'SUNPHARMA', exchange: 'NSE_FO', expiry_date: '2026-11-23', product: 'DELIVERY', quantity: 350, average_price: 1918 });
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snap));
    const bogus = { id: 'f1', sym: 'SUNPHARMA', broker: 'rupeezy', qty: 350, price: 1918, date: daysAgo(1), lev: 1, src: 'broker' };
    const p = await page({ gh, storage: { 'mtf.positions': [...MANUAL, bogus] } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3500);
    assert.deepEqual((await positions(p)).map((x) => x.sym).sort(), ['CDSL', 'ENTERO'], 'futures lot removed, not re-added');
    assert.equal((await closed(p)).length, 0, 'removed, not booked as a sale');
    assert.doesNotMatch(await text(p, '[data-acct-card="rupeezy"]'), /differ/);
    await p.context().close();
  });

  await scenario('a sale is recorded once: duplicates removed, and sold shares still listed until settlement are not added back', async () => {
    const sale = { id: 'c1', sym: 'NAVINFLUOR', broker: 'kotak', qty: 51, buy: 9122.45, sell: 10010, buyDate: daysAgo(4), sellDate: daysAgo(1), lev: 4, charges: 2522, interest: 278, pnl: 42466, own: 116000, fills: [{ id: 'k:x', qty: 51 }] };
    const gh = new FakeGitHub();
    // The morning after the sale: Kotak's settled list still shows the 51 shares, and the trade book is empty.
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 300, 1302], ['NAVINFLUOR', 51, 9122.45]], rupeezy: [['ENTERO', 100, 2000]] })));
    // The same sale three times: once from your lot, twice from re-added shares at Kotak's average, a day later.
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.closed': [{ ...sale, id: 'c0', buy: 9128.1, buyDate: daysAgo(3), fills: undefined }, sale, { ...sale, id: 'c2', buy: 9128.1, buyDate: daysAgo(3), fills: undefined }] } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3500);
    assert.deepEqual((await closed(p)).map((x) => x.id), ['c1'], 'one record per sale: the one booked from a fill');
    assert.ok(!(await positions(p)).some((x) => x.sym === 'NAVINFLUOR'), 'sold shares not added back');
    assert.doesNotMatch(await text(p, '[data-acct-card="kotak"]'), /differ/);
    await p.context().close();
  });

  await scenario('estimated sales split across lots are repaired; Undo sale puts one back by hand', async () => {
    const t0 = Date.parse(`${daysAgo(1)}T15:00:00+05:30`);
    const est = (id, qty, buy, buyDate) => ({ id: `${t0.toString(36)}${id}`, sym: 'NUVAMA', broker: 'kotak', qty, buy, sell: 1886, buyDate, sellDate: daysAgo(1), lev: 3, charges: 100, interest: 20, pnl: -100, own: 1000, est: true });
    const back = { id: `${(t0 + 3_600_000).toString(36)}zz`, sym: 'NUVAMA', broker: 'kotak', qty: 113, price: 1918, date: daysAgo(1), lev: 3, src: 'broker', cash: 0 };
    const tata = { id: 't1', sym: 'TATACOMM', broker: 'rupeezy', qty: 135, buy: 1762, sell: 1762, buyDate: daysAgo(5), sellDate: daysAgo(1), lev: 1, charges: 665, interest: 0, pnl: -665, own: 237870, est: true };
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 300, 1302], ['NUVAMA', 113, 1918]], rupeezy: [['ENTERO', 100, 2000]] })));
    const p = await page({ gh, storage: { 'mtf.positions': [...MANUAL, back], 'mtf.closed': [est('a', 101, 1921, daysAgo(9)), est('b', 12, 1876, daysAgo(7)), tata], 'mtf.posView': { mode: 'closed', sort: 'risk' } } });
    await p.goto(url);
    await p.waitForSelector('.pr-modes');
    await settle(p, 3500);
    const nuv = (await positions(p)).filter((x) => x.sym === 'NUVAMA').map((x) => [x.qty, x.price, x.date]).sort((x, y) => y[0] - x[0]);
    assert.deepEqual(nuv, [[101, 1921, daysAgo(9)], [12, 1876, daysAgo(7)]], 'both lots back as they were');
    assert.deepEqual((await closed(p)).map((x) => x.sym), ['TATACOMM']);
    // TATACOMM: estimated, nothing came back yet. Undo sale puts it back in Open.
    await p.click('[data-cl-group="TATACOMM"] > summary'); // trades sit inside their stock's row
    await p.click('[data-closed-undo="t1"]');
    await p.waitForTimeout(300);
    assert.equal((await closed(p)).length, 0);
    assert.deepEqual((await positions(p)).filter((x) => x.sym === 'TATACOMM').map((x) => [x.qty, x.price, x.broker]), [[135, 1762, 'rupeezy']]);
    await p.context().close();
  });

  await scenario("Rupeezy's own reports: interest charged in Details, its P&L next to the trades here", async () => {
    const snap = snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]] });
    const month = TODAY.slice(0, 7);
    snap.brokers.rupeezy.raw.reports = {
      interest: { status: 'success', data: [{ date: `${month}-01`, interest_amount: 60.5 }, { date: `${month}-02`, interest_amount: 60.5 }, { date: '2026-04-10', interest_amount: 100 }] },
      pnl: { status: 'success', data: [{ symbol: 'TATACOMM', pnl: 3600 }, { symbol: 'ENTERO', pnl: -600 }] },
    };
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snap));
    const sold = { id: 's1', sym: 'TATACOMM', broker: 'rupeezy', qty: 135, buy: 1762, sell: 1790, buyDate: daysAgo(5), sellDate: TODAY, lev: 1, charges: 600, interest: 0, pnl: 3180, own: 237870, fills: [{ id: 'rt:T1', qty: 135 }] };
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.closed': [sold], 'mtf.posView': { mode: 'details', sort: 'risk' } } });
    await p.goto(url);
    await p.waitForSelector('.dt');
    await settle(p, 3000);
    assert.match(await text(p, '.dt-cards'), /Rupeezy's own report: ₹121 charged this month, ₹221 since 1 April\./);
    await p.click('[data-posmode="closed"]');
    await p.click('[data-period="fy"]');
    await p.waitForTimeout(300);
    // Here: 3,180 + 600 charges = 3,780 before charges vs Rupeezy's 3,000: flagged.
    assert.match(await text(p, '.ps-check'), /Rupeezy's own P&L report, this FY: \+₹3,000\. Rupeezy trades here, before charges and interest: \+₹3,780\. They differ/);
    await p.context().close();
  });

  await scenario("an estimated sale gets the broker's real sell price and day from its tradebook", async () => {
    const est = { id: 'e1', sym: 'TATACOMM', broker: 'rupeezy', qty: 135, buy: 1762, sell: 1762, buyDate: daysAgo(6), sellDate: daysAgo(1), lev: 1, charges: 665, interest: 0, pnl: -665, own: 237870, est: true };
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]], fills: { rupeezy: [['TATACOMM', 'S', 135, 1790.5, daysAgo(2)]] } })));
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.closed': [est] } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3000);
    const [c] = await closed(p);
    assert.deepEqual([c.id, c.sell, c.sellDate, !!c.est, c.fills?.length], ['e1', 1790.5, daysAgo(2), false, 1]);
    assert.ok(c.pnl > 0, `real P&L ${c.pnl}`);
    await p.context().close();
  });

  await scenario("a buy that isn't settled yet isn't a sale or a difference the next day", async () => {
    const gh = new FakeGitHub();
    // NUVAMA bought yesterday (in the fill log); Kotak's settled list doesn't have it yet.
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]], fills: { kotak: [['NUVAMA', 'B', 50, 1880, daysAgo(1)]] } })));
    const nuv = { id: 'n1', sym: 'NUVAMA', broker: 'kotak', qty: 50, price: 1880, date: daysAgo(1), lev: 3, src: 'broker', cash: 0, fills: [{ id: 'k:NUVAMA:B:x:0', qty: 50 }] };
    const p = await page({ gh, storage: { 'mtf.positions': [...MANUAL, nuv] } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3500);
    assert.equal((await positions(p)).find((x) => x.sym === 'NUVAMA')?.qty, 50, 'kept');
    assert.equal((await closed(p)).length, 0);
    assert.doesNotMatch(await text(p, '[data-acct-card="kotak"]'), /differ/);
    await p.context().close();
  });

  await scenario("Kotak: today's trades count before settlement, with exact fill prices", async () => {
    const gh = new FakeGitHub();
    // Settled holdings still show 300 CDSL and no NUVAMA; today's trade book has a NUVAMA buy and a CDSL sell.
    gh.put('data/broker.enc.json', await encrypt(snapshot({
      kotak: [['CDSL', 300, 1302]],
      kotakTrades: [['NUVAMA', 'B', 50, 1887.25], ['CDSL', 'S', 100, 1512.4]],
      rupeezy: [['ENTERO', 100, 2000]],
    })));
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 4000);
    const list = await positions(p);
    const nuv = list.find((x) => x.sym === 'NUVAMA');
    assert.ok(nuv, 'NUVAMA bought today shows up before settlement');
    assert.equal(nuv.qty, 50);
    assert.equal(nuv.price, 1887.25, 'exact fill price, not a derived average');
    assert.equal(nuv.lev, lev('NUVAMA', 'kotak'), 'Kotak funds it: MTF at the broker rate');
    assert.equal(list.find((x) => x.sym === 'CDSL').qty, 200, 'the sell in the trade book books at once');
    const c = await closed(p);
    assert.equal(c.length, 1);
    assert.equal(c[0].sell, 1512.4, 'exact sell price');
    assert.ok(!c[0].est, 'not marked as estimated');
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('after a tax P&L import, a sale the statement has is never booked again from the broker fills', async () => {
    const gh = new FakeGitHub();
    // Kotak no longer holds NUVAMA; its sell is in the fill log and in the imported statement.
    gh.put('data/broker.enc.json', await encrypt(snapshot({
      kotak: [['CDSL', 10, 1300]], rupeezy: [['ENTERO', 100, 2000]],
      fills: { kotak: [['NUVAMA', 'S', 10, 2000, daysAgo(3)], ['CDSL', 'S', 5, 1400, daysAgo(0)]] },
    })));
    const lots = [
      { id: 'n', sym: 'NUVAMA', broker: 'kotak', qty: 10, price: 1900, date: daysAgo(20), lev: 3 }, // left open here
      { id: 'c', sym: 'CDSL', broker: 'kotak', qty: 15, price: 1300, date: daysAgo(20), lev: 4 },
      { id: 'e', sym: 'ENTERO', broker: 'rupeezy', qty: 100, price: 2000, date: daysAgo(20), lev: 2.89 },
    ];
    const base = { broker: 'kotak', buyDate: daysAgo(20), lev: 3, charges: 30, interest: 40, own: 6333 };
    const fromStatement = { ...base, id: 'tx1', sym: 'NUVAMA', qty: 10, buy: 1900, sell: 2000, sellDate: daysAgo(3), pnl: 930, src: 'taxpnl' };
    // Booked by an earlier sync after the import: the same sale again (the bug), and a loss that never happened.
    const twice = { ...base, id: 'dup', sym: 'NUVAMA', qty: 10, buy: 2100, sell: 2000, sellDate: daysAgo(3), pnl: -1070, fills: [{ id: 'x', qty: 10 }] };
    const tax = { kotak: { from: '2026-04-01', to: daysAgo(0), trades: 1, gross: 1000, charges: 30, unmatched: [], importedAt: new Date(clock()).toISOString() } };
    const p = await page({ gh, storage: { 'mtf.positions': lots, 'mtf.closed': [fromStatement, twice], 'mtf.taxpnl': tax } });
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3500);
    const c = await closed(p);
    // The duplicate is gone; the lot left open closes without a second sale; today's CDSL sell (after the
    // statement) is booked as usual.
    assert.deepEqual(c.map((x) => [x.sym, x.sellDate, x.src ?? 'fill']).sort(), [['CDSL', daysAgo(0), 'fill'], ['NUVAMA', daysAgo(3), 'taxpnl']]);
    assert.deepEqual((await positions(p)).map((x) => [x.sym, x.qty]).sort(), [['CDSL', 10], ['ENTERO', 100]]);
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('Details tab: net if sold now, interest per day and so far, by broker and position', async () => {
    const gh = await seededSync();
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.posView': { mode: 'details', sort: 'risk' } } });
    await p.goto(url);
    await p.waitForSelector('.dt');
    await settle(p, 4000);
    const list = await positions(p);
    // Interest = broker's money (value at purchase - initial margin) x rate / 365, per calendar day since buying.
    const funded = (x) => x.qty * x.price - (x.qty * x.price) / x.lev;
    const perDay = list.reduce((t, x) => t + (funded(x) * rateOn(x.broker, TODAY)) / 36500, 0); // today's rate
    const hero = await text(p, '.hero');
    assert.match(hero, /^Net P&L if you sold everything now [+−]₹[\d,]+/);
    const shown = Number(hero.match(/Interest per day ₹([\d,.]+)/)[1].replace(/,/g, ''));
    assert.ok(Math.abs(shown - perDay) < 1, `per day ₹${shown} vs ₹${perDay.toFixed(2)}`);
    const cdsl = await text(p, '.dt-row[data-open-pos="CDSL"]');
    const cdslSoFar = Math.round((funded(MANUAL[0]) * rateDays('kotak', MANUAL[0].date)) / 36500); // each day at its rate
    assert.ok(cdsl.startsWith(`CDSL 20 days, Kotak ${rateOn('kotak', TODAY)}%`), cdsl);
    assert.ok(cdsl.endsWith(`₹${cdslSoFar.toLocaleString('en-IN')}`), `CDSL so far ₹${cdslSoFar}: "${cdsl}"`);
    assert.match(await text(p, '.dt-row[data-open-pos="NUVAMA"]'), /Starts tomorrow/);
    assert.ok((await text(p, '.dt')).includes(`Interest by broker Kotak Neo ${rateOn('kotak', TODAY)}% a year`));
    // Charges and realised come first, as one compact card.
    const dt = await text(p, '.dt');
    assert.ok(dt.indexOf('Charges paid when buying') < dt.indexOf('Interest by broker'), 'charges before interest');
    assert.match(dt, /^This week This month Last month This FY All time Charges paid when buying .*₹[\d,]+ Charges due when you sell .*₹[\d,]+ Realised P&L, all time \+₹0 booked here, \+₹0 earlier edit \+₹0/);
    p.nextPrompt = '105000';
    await p.click('.kvc [data-pnl-start]');
    await p.waitForTimeout(300);
    assert.match(await text(p, '.kvc'), /Realised P&L, all time \+₹0 booked here, \+₹1,05,000 earlier edit \+₹1,05,000/);
    await noOverflow(p);
    await shot(p, 'details-phone');
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario("tax P&L import: the brokers' statements replace closed trades for their dates and close sold lots", async () => {
    const gh = new FakeGitHub();
    // Kotak no longer holds CDSL (sold 20 Nov, per its statement); Rupeezy holds 50 of the 100 ENTERO here.
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['NUVAMA', 10, 1900]], rupeezy: [['ENTERO', 50, 2000]] })));
    const cdsl = { id: 'c', sym: 'CDSL', broker: 'kotak', qty: 300, price: 1300, date: '2026-11-10', lev: 4, cash: 97500 };
    const ent = { id: 'e', sym: 'ENTERO', broker: 'rupeezy', qty: 100, price: 2000, date: '2026-11-10', lev: 2.89 };
    const nuv = { id: 'n', sym: 'NUVAMA', broker: 'kotak', qty: 10, price: 1900, date: '2026-11-10', lev: 3 };
    // Recorded here before: a guessed CDSL sale (to be replaced), and a sale before 1 April (kept: outside the statement).
    const guessed = { id: 'g', sym: 'CDSL', broker: 'kotak', qty: 100, buy: 1300, sell: 1400, buyDate: '2026-11-10', sellDate: '2026-11-19', lev: 4, charges: 100, interest: 50, pnl: 9850, own: 32500, est: true };
    const old = { ...guessed, id: 'o', sym: 'BSE', buyDate: '2026-03-01', sellDate: '2026-03-20', est: undefined };
    const p = await page({ gh, storage: { 'mtf.positions': [cdsl, ent, nuv], 'mtf.closed': [guessed, old] } });
    await p.goto(url);
    await p.waitForSelector('.manage');
    await settle(p, 3000);
    await p.click('.manage > summary');
    await p.setInputFiles('.manage .taxpnl-import', [path.join(__dirname, 'fixtures/kotak-taxpnl.xlsx'), path.join(__dirname, 'fixtures/rupeezy-taxpnl.xlsx')]);
    await p.waitForTimeout(1500);
    const c = await closed(p);
    const k = c.filter((x) => x.broker === 'kotak' && x.sellDate >= '2026-04-01').sort((a, b) => a.sym.localeCompare(b.sym));
    // Kotak: CDSL 300 at the trade prices (charges taken back out of Kotak's amounts) and an intraday HDFC Bank trade.
    assert.deepEqual(k.map((x) => [x.sym, x.qty, x.buy, x.sell, x.buyDate, x.sellDate, x.charges, x.src]), [
      ['CDSL', 300, 1300, 1450, '2026-11-10', '2026-11-20', 1175, 'taxpnl'],
      ['HDFCBANK', 10, 800, 810, '2026-11-18', '2026-11-18', 12, 'taxpnl'],
    ]);
    // CDSL took the leverage of the record it replaced (4x); interest is 10 nights at 9.69% on 3/4 of 3,90,000.
    const cd = k[0];
    assert.equal(cd.lev, 4);
    assert.equal(cd.interest, Math.round(292500 * 9.69 * 10 / 36500 * 100) / 100);
    assert.equal(cd.pnl, Math.round((45000 - 1175 - cd.interest) * 100) / 100);
    assert.equal(k[1].lev, 1, 'intraday: no interest');
    assert.ok(c.some((x) => x.id === 'o'), 'a sale before the statement period is kept');
    assert.ok(!c.some((x) => x.id === 'g'), 'the guessed sale is replaced');
    // Rupeezy: the two intraday parts are one trade; ENTERO's 50 sold.
    const r = c.filter((x) => x.broker === 'rupeezy').sort((a, b) => a.sym.localeCompare(b.sym));
    assert.deepEqual(r.map((x) => [x.sym, x.qty, x.buy, x.sell]), [['BAJAJHCARE', 20, 434, 480], ['ENTERO', 50, 2000, 2100]]);
    // Open lots: CDSL gone (Kotak has none), ENTERO down to the 50 Rupeezy still holds, NUVAMA untouched.
    const pos = (await positions(p)).map((x) => [x.sym, x.qty]).sort();
    assert.deepEqual(pos, [['ENTERO', 50], ['NUVAMA', 10]]);
    // Details shows each statement's totals; the Closed tab marks where each sale came from.
    await p.click('[data-posmode="details"]');
    await p.waitForSelector('.lg-card');
    const cards = await p.$$eval('.lg-card', (e) => e.map((x) => x.innerText.replace(/\s+/g, ' ').trim()));
    assert.match(cards[0], /^Kotak Neo 1 Apr to \d+ \w+ Sales 2 .*Gross P&L \+₹45,100 .*Charges ₹1,187/);
    assert.match(cards[1], /^Rupeezy 1 Apr to 17 Dec Sales 2/);
    await p.click('[data-posmode="closed"]');
    await p.click('[data-period="all"]');
    await p.waitForTimeout(200);
    await p.click('[data-cl-group="CDSL"] > summary');
    assert.match(await text(p, '[data-cl-group="CDSL"]'), /Kotak's tax P&L/);
    // Charges paid opens a breakdown by kind and broker, from the statements' own columns.
    await p.click('[data-charges-toggle]');
    await p.waitForSelector('.cb');
    const cb = await text(p, '.cb');
    assert.match(cb, /^On closed trades Kotak Rupeezy Total Brokerage — ₹3 ₹3 STT ₹827 ₹6 ₹833 Exchange, SEBI & stamp duty ₹360 ₹2 ₹362 GST — ₹1 ₹1 Not itemised \(older records\) ₹100 — ₹100 Total ₹1,287 ₹12 ₹1,299/);
    // Open counts stocks: 2 (ENTERO, NUVAMA), not lots.
    assert.match(await text(p, '[data-posmode="open"]'), /^Open 2$/);
    const synced = await p.evaluate(() => JSON.parse(localStorage.getItem('mtf.taxpnl')));
    assert.deepEqual(Object.keys(synced).sort(), ['kotak', 'rupeezy']);
    await noOverflow(p);
    await shot(p, 'taxpnl-phone');
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('Connect Rupeezy saves the sign-in code encrypted and starts the quick sync', async () => {
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 100, 1302]], rupeezyOk: false })));
    const p = await page({ gh, storage: { 'mtf.positions': [MANUAL[0]], 'mtf.rupeezyApp': 'APP1' } });
    await p.route('https://flow.rupeezy.in/**', (r) => r.fulfill({ status: 200, contentType: 'text/html', body: 'rupeezy' }));
    await p.goto(url);
    await p.waitForSelector('.acct[data-acct="rupeezy"]');
    await settle(p, 2500);
    // No Rupeezy holdings and a failed sync: Portfolio still shows the account, with Connect on it.
    assert.match(await text(p, '.acct[data-acct="rupeezy"]'), /Rupeezy Not signed in today .*Sign in/);
    await Promise.all([p.waitForURL(/flow\.rupeezy\.in/), p.click('.acct[data-acct="rupeezy"] [data-connect-rupeezy]')]);
    assert.match(p.url(), /applicationId=APP1/);
    await p.goto(`${url}?auth=CODE9`);
    await p.waitForTimeout(2500);
    assert.ok(gh.files['data/rupeezy_auth.enc.json'], 'sign-in code saved');
    assert.ok(!gh.files['data/rupeezy_auth.enc.json'].text.includes('CODE9'), 'saved encrypted');
    assert.ok(gh.dispatches.includes('brokers.yml'), 'quick sync started');
    assert.equal(new URL(p.url()).search, '', 'code removed from the address bar');
    await p.context().close();
  });

  await scenario('Rupeezy signed out: the site asks for the sign-in first (banner, Refresh, notification link)', async () => {
    const gh = new FakeGitHub();
    const snap = snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]] });
    snap.brokers.rupeezy = { ...snap.brokers.rupeezy, ok: false, error: 'Rupeezy session expired. Tap Connect Rupeezy on the site' };
    gh.put('data/broker.enc.json', await encrypt(snap));
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.rupeezyApp': 'APP1' } });
    await p.route('https://flow.rupeezy.in/**', (r) => r.fulfill({ status: 200, contentType: 'text/html', body: 'rupeezy' }));
    await p.goto(url);
    await p.waitForSelector('.hero');
    await settle(p, 3000);
    // First thing on Portfolio: the sign-in.
    // No banner: a quiet chip on the Rupeezy card does the sign-in.
    assert.equal(await p.$('.rz-signin'), null);
    assert.equal(await text(p, '[data-acct-card="rupeezy"] .acct-chip'), 'Sign in');
    await p.evaluate(() => { document.querySelectorAll('[data-acct-toggle]').forEach((b) => (b).click()); });
    await p.screenshot({ path: path.join(SHOTS, 'rupeezy-signed-out-phone.png'), fullPage: true });
    // Refresh asks for the sign-in first (the dialog is accepted) and goes to Rupeezy instead of syncing.
    await Promise.all([p.waitForURL(/flow\.rupeezy\.in/), p.click('#refresh')]);
    assert.equal(gh.dispatches.length, 0, 'nothing started before the sign-in');
    await p.context().close();
    // The morning notification's link goes straight to Rupeezy's sign-in.
    const q = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.rupeezyApp': 'APP1' } });
    await q.route('https://flow.rupeezy.in/**', (r) => r.fulfill({ status: 200, contentType: 'text/html', body: 'rupeezy' }));
    await Promise.all([q.waitForURL(/flow\.rupeezy\.in.*applicationId=APP1/), q.goto(`${url}#rupeezy-login`)]);
    await q.context().close();
    // Signed in: no banner.
    const ok = new FakeGitHub();
    ok.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]] })));
    const r = await page({ gh: ok, storage: { 'mtf.positions': MANUAL } });
    await r.goto(url);
    await r.waitForSelector('.hero');
    await settle(r, 3000);
    assert.equal(await r.$('.acct-chip'), null);
    await r.context().close();
  });

  await scenario('failures say why: refresh run reason in the header, broker problems on the cards', async () => {
    const gh = new FakeGitHub();
    const t = (h) => new Date(clock() - h * 3_600_000).toISOString();
    // Three failed hourly runs after one that worked; the newest failed in "Merge" with a Python error.
    gh.runs['refresh.yml'] = [
      { id: 10, status: 'completed', conclusion: 'success', created_at: t(4), html_url: 'https://x/10' },
      { id: 11, status: 'completed', conclusion: 'failure', created_at: t(3), html_url: 'https://x/11' },
      { id: 12, status: 'completed', conclusion: 'failure', created_at: t(2), html_url: 'https://x/12' },
      { id: 13, status: 'completed', conclusion: 'failure', created_at: t(1), html_url: 'https://x/13' },
    ];
    gh.jobs['13'] = [{ id: 99, conclusion: 'failure', steps: [{ name: 'Broker accounts (read-only)', conclusion: 'success' }, { name: 'Merge', conclusion: 'failure' }] }];
    gh.annotations['99'] = [
      { annotation_level: 'failure', message: 'ValueError: too many values to unpack (expected 2)' },
      { annotation_level: 'failure', message: 'Process completed with exit code 1.' },
      { annotation_level: 'warning', message: 'Node.js 20 is deprecated.' },
    ];
    // Kotak: login rejected (last good data two days old); Rupeezy: never connected.
    const snap = snapshot({ kotak: [['CDSL', 300, 1302]], at: t(50) });
    snap.brokers.kotak = { ...snap.brokers.kotak, ok: false, error: 'Kotak login: HTTP 401 (Invalid TOTP)', failedAt: t(1) };
    delete snap.brokers.rupeezy;
    gh.put('data/broker.enc.json', await encrypt(snap));
    const p = await page({ gh, storage: { 'mtf.positions': [MANUAL[0]] } });
    await p.route(`**${BASE}data/meta.json`, async (r) => {
      const meta = JSON.parse(fs.readFileSync(path.join(ROOT, 'public/data/meta.json'), 'utf8'));
      return r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ...meta, generatedAt: t(4) }) });
    });
    await p.goto(url);
    await p.waitForSelector('.run-failed');
    const head = await text(p, '.run-failed');
    assert.match(head, /^Hourly data refresh failed, 3 runs in a row since .*Failed at "Merge"\. ValueError: too many values to unpack \(expected 2\) Open the run on GitHub$/);
    assert.equal(await p.getAttribute('.run-failed a', 'href'), 'https://x/13');
    await settle(p, 2500);
    // Kotak's card, collapsed, looks like a synced one plus a quiet chip; opened, it says what failed and the fix.
    assert.match(await text(p, '[data-acct-card="kotak"]'), /^Kotak Neo ₹[\d,]+ spare Not synced$/);
    await p.click('[data-acct-toggle="kotak"]');
    assert.match(await text(p, '[data-acct-card="kotak"] .acct-issue'), /^Figures from .*, moved with prices since\. Kotak login: HTTP 401 \(Invalid TOTP\)\. Kotak secrets Sync now$/);
    assert.match(await p.getAttribute('[data-acct-card="kotak"] a.link-btn', 'href'), /\/settings\/secrets\/actions$/);
    // Rupeezy, not connected: an empty card with Sign in.
    assert.match(await text(p, '.acct[data-acct="rupeezy"]'), /^Rupeezy Not connected Sign in once a day to sync Rupeezy\. Sign in$/);
    // Refresh runs the quick sync and, since the full refresh last failed, that one too.
    await p.click('#refresh');
    await p.waitForTimeout(1500);
    assert.deepEqual([...gh.dispatches].sort(), ['brokers.yml', 'refresh.yml']);
    assert.match(await text(p, '#status'), /Full refresh running/);
    await p.context().close();
  });

  await scenario('a broker not synced for hours is shown as out of date, with Sync now', async () => {
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]], at: new Date(clock() - 6 * 3_600_000).toISOString() })));
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL } });
    await p.goto(url);
    await p.waitForSelector('.accts');
    await settle(p, 3000);
    assert.match(await text(p, '[data-acct-card="kotak"]'), /^Kotak Neo ₹[\d,]+ spare Out of date$/);
    await p.click('[data-acct-card="kotak"] .acct-chip[data-sync-now]');
    await p.waitForTimeout(500);
    assert.ok(gh.dispatches.includes('brokers.yml'), 'Sync now starts the quick sync');
    await p.context().close();
  });

  await scenario('watchlist news: a News tag on the row, headlines in the stock sheet', async () => {
    const gh = new FakeGitHub();
    gh.put('data/pins.json', JSON.stringify({ pins: ['CDSL', 'ENTERO'] }));
    const at = (h) => new Date(clock() - h * 3_600_000).toISOString();
    const p = await page({ gh, storage: { 'mtf.view': 'pinned' } });
    await p.route(`**${BASE}data/news.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ stocks: {
      CDSL: [
        { id: 'a', t: 'CDSL shares slip after SEBI circular on demat fees', src: 'Mint', url: 'https://www.livemint.com/a', at: at(2),
          also: [{ id: 'c', t: 'CDSL falls as SEBI demat fee circular hits', src: 'Economic Times', url: 'https://economictimes.indiatimes.com/c', at: at(1) }] },
        { id: 'b', t: 'CDSL Q2 results: profit up 18%', src: 'Moneycontrol', url: 'https://www.moneycontrol.com/b', at: at(30) },
      ],
    } }) }));
    await p.goto(url);
    await p.waitForSelector('.row[data-sym="CDSL"]');
    await settle(p, 1500);
    // Only the last day's headline counts on the row.
    assert.match(await text(p, '.row[data-sym="CDSL"]'), /News 1/);
    assert.doesNotMatch(await text(p, '.row[data-sym="ENTERO"]'), /News/);
    await p.click('.row[data-sym="CDSL"] .flag.news');
    await p.waitForSelector('#popover .att-item');
    assert.match(await text(p, '#popover'), /CDSL shares slip after SEBI circular on demat fees Mint, 2 h ago Read/);
    assert.equal(await p.getAttribute('#popover .tl-link', 'href'), 'https://www.livemint.com/a');
    await p.keyboard.press('Escape');
    await p.click('.row[data-sym="CDSL"]', { position: { x: 30, y: 20 } }); // the stock's sheet
    await p.waitForSelector('#sheet[open]');
    await p.click('[data-sheet-tab="news"]');
    const panel = await text(p, '.sheet-panel');
    // The same story from a second outlet shows once, with a link to the other copy.
    assert.match(panel, /^CDSL shares slip after SEBI circular on demat fees Mint · 2 h ago · 2 sources Also on Economic Times CDSL Q2 results: profit up 18% Moneycontrol · /);
    assert.match(await text(p, '[data-sheet-tab="news"]'), /News 2/);
    assert.equal(await p.getAttribute('.news-also a', 'href'), 'https://economictimes.indiatimes.com/c');
    await noOverflow(p);
    await p.context().close();
  });

  await scenario('news on a held stock: the phone link opens its News tab, and the bell lists it with Read', async () => {
    const gh = new FakeGitHub();
    gh.put('data/pins.json', JSON.stringify({ pins: ['CDSL', 'ENTERO'] }));
    const at = (h) => new Date(clock() - h * 3_600_000).toISOString();
    const lot = { id: 'c', sym: 'CDSL', broker: 'kotak', qty: 10, price: 1300, date: daysAgo(5), lev: 4 };
    const p = await page({ gh, storage: { 'mtf.positions': [lot], 'mtf.view': 'pinned' } });
    await p.route(`**${BASE}data/news.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ stocks: {
      CDSL: [{ id: 'a', t: 'CDSL Price Movement Clarification', src: 'Kalkine India', url: 'https://example.com/cdsl', at: at(1) }],
      ENTERO: [{ id: 'b', t: 'Entero Healthcare wins tender', src: 'ET', url: 'https://example.com/e', at: at(2) }],
    } }) }));
    await p.goto(`${url}#news=CDSL`);
    await p.waitForSelector('#sheet[open] .news-list');
    assert.match(await text(p, '.sheet-panel'), /^CDSL Price Movement Clarification Kalkine India · 1 h ago/);
    assert.equal(await p.evaluate(() => location.hash), '', 'the link is used once');
    await p.keyboard.press('Escape');
    // The bell: the held stock's headline is an alert with a Read link; a stock you don't hold isn't.
    await p.click('#bell');
    await p.waitForSelector('.al-sheet');
    const sheet = await text(p, '.al-sheet');
    assert.match(sheet, /News CDSL Price Movement Clarification \(Kalkine India\) Read/);
    assert.doesNotMatch(sheet, /Entero Healthcare wins tender/);
    assert.equal(await p.getAttribute('.al-line.is-news .al-link', 'href'), 'https://example.com/cdsl');
    await p.click('[data-alert-level="news"]');
    assert.equal(await p.$$eval('.al-line', (e) => e.length), 1);
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('a flag card closes with its × or a tap outside, and that tap does nothing else', async () => {
    const gh = new FakeGitHub();
    gh.put('data/pins.json', JSON.stringify({ pins: ['CDSL', 'ENTERO'] }));
    const at = (h) => new Date(clock() - h * 3_600_000).toISOString();
    const p = await page({ gh, storage: { 'mtf.view': 'pinned' } });
    await p.route(`**${BASE}data/news.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ stocks: {
      CDSL: [{ id: 'a', t: 'CDSL shares slip', src: 'Mint', url: 'https://example.com/a', at: at(2) }] } }) }));
    await p.goto(url);
    await p.waitForSelector('.row[data-sym="CDSL"] .flag.news');
    await settle(p, 800);
    await p.click('.row[data-sym="CDSL"] .flag.news');
    await p.waitForSelector('#popover:not([hidden]) [data-pop-close]');
    await p.click('#popover [data-pop-close]');
    assert.equal(await p.isHidden('#popover'), true, '× closes it');
    await p.click('.row[data-sym="CDSL"] .flag.news');
    await p.waitForSelector('#popover:not([hidden])');
    // A tap on another stock's row: closes the card, doesn't open that stock.
    await p.click('.row[data-sym="ENTERO"]', { position: { x: 30, y: 20 } });
    await p.waitForTimeout(300);
    assert.equal(await p.isHidden('#popover'), true, 'a tap outside closes it');
    assert.equal(await p.$('#sheet[open]'), null, 'and does nothing else');
    // The next tap works as usual.
    await p.click('.row[data-sym="ENTERO"]', { position: { x: 30, y: 20 } });
    await p.waitForSelector('#sheet[open]');
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('live prices: Kotak websocket sign-in, subscription and ticks', async () => {
    const gh = new FakeGitHub();
    gh.put('data/pins.json', JSON.stringify({ pins: ['CDSL', 'ENTERO'] }));
    gh.put('data/kotak_feed.enc.json', await encrypt({ url: 'wss://feed.test/apifeed', user: 'ABC12', sid: 's2', at: new Date(clock()).toISOString() }));
    const p = await page({ gh, storage: { 'mtf.view': 'pinned' } });
    const seen = { auth: null, subs: [] };
    // A market picture (level 4) for one stock, laid out as Kotak's guide documents it.
    const picture = (token, ltp, vol) => {
      const b = Buffer.alloc(144);
      b.writeUInt16LE(144, 0); b.writeUInt16LE(7208, 2); b.writeInt8(1, 4); b.writeUInt8(4, 5);
      b.writeUInt32LE(token, 9); b.writeBigUInt64LE(BigInt(vol), 29);
      for (const [o, v] of [[53, ltp], [57, ltp], [61, ltp + 500], [65, ltp - 500], [69, ltp]]) b.writeUInt32LE(v, o);
      return b;
    };
    await p.routeWebSocket('wss://feed.test/**', (ws) => {
      ws.onMessage((m) => {
        const j = JSON.parse(String(m));
        if (j.user) {
          seen.auth = j;
          ws.send(JSON.stringify({ message_code: 1117, format: 'native_batch', exchanges: { nse_cm: { divider: 100 } } }));
        } else if (j.event === 'subscribeScrips') {
          seen.subs.push(j.inputtoken);
          ws.send(Buffer.concat([picture(21174, 160055, 4321000), Buffer.from([1])])); // plus a stray byte: ignored
        }
      });
    });
    await p.goto(url);
    await p.waitForSelector('.live-pill.is-live', { timeout: 15000 });
    assert.deepEqual([seen.auth.user, seen.auth.auth, seen.auth.format, seen.auth.source], ['ABC12', 's2', 'native_batch', 'NEOTRADEAPI']);
    assert.ok(seen.subs.join(',').split(',').includes('nse_cm|21174'), seen.subs.join(','));
    await settle(p, 2500); // ticks redraw at most every 2 s
    await p.click('.row[data-sym="CDSL"]', { position: { x: 30, y: 20 } });
    await p.waitForSelector('#sheet[open]');
    await p.click('[data-sheet-tab="market"]');
    assert.match(await text(p, '#sheet'), /Price ₹1,600\.55/);
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('margin alarm: a live fall in a held stock sounds once and stays up top', async () => {
    const gh = new FakeGitHub();
    gh.put('data/kotak_feed.enc.json', await encrypt({ url: 'wss://feed.test/apifeed', user: 'ABC12', sid: 's2', at: new Date(clock()).toISOString() }));
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL } });
    const prev = PRICES.CDSL * 0.99; // the fixture's previous close
    const drop = Math.round(prev * 0.92 * 100); // 8% down, in paise
    const picture = (token, ltp) => {
      const b = Buffer.alloc(144);
      b.writeUInt16LE(144, 0); b.writeUInt16LE(7208, 2); b.writeInt8(1, 4); b.writeUInt8(4, 5);
      b.writeUInt32LE(token, 9); b.writeBigUInt64LE(1000n, 29);
      for (const o of [53, 57, 61, 65, 69]) b.writeUInt32LE(ltp, o);
      return b;
    };
    let socket;
    await p.routeWebSocket('wss://feed.test/**', (ws) => {
      socket = ws;
      ws.onMessage((m) => {
        const j = JSON.parse(String(m));
        if (j.user) ws.send(JSON.stringify({ message_code: 1117, exchanges: { nse_cm: { divider: 100 } } }));
        else if (j.event === 'subscribeScrips') ws.send(picture(21174, drop));
      });
    });
    await p.goto(url);
    await p.waitForSelector('#alarm', { timeout: 15000 });
    assert.match(await text(p, '#alarm'), /CDSL −?-?8\.0% today/);
    assert.equal(await p.$eval('#alarm', (e) => e.className), 'alarm is-l2');
    await p.evaluate(() => window.scrollTo(0, 0));
    await p.screenshot({ path: path.join(SHOTS, 'alarm-ticker-phone.png') });
    const marks = await p.evaluate(() => JSON.parse(localStorage.getItem('mtf.alarmSeen')).keys);
    assert.equal(marks['drop:CDSL'], 2);
    // Back up: the bar goes away.
    socket.send(picture(21174, Math.round(prev * 100)));
    await p.waitForSelector('#alarm', { state: 'detached', timeout: 8000 });
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('volume with delivery: the row tag, the popover and the stock tiles', async () => {
    const gh = new FakeGitHub();
    gh.put('data/pins.json', JSON.stringify({ pins: ['CDSL', 'ENTERO'] }));
    const real = JSON.parse(marketFile());
    real.deliv = { ...real.deliv,
      CDSL: { d: 68.7, avg: 51, date: TODAY, q: 230000, qAvg: 100000 }, // 2.3× volume, 69% delivered
      ENTERO: { d: 40, avg: 45, date: TODAY, q: 500000, qAvg: 100000 } }; // a spike traded within the day
    real.prices.ENTERO = { ...real.prices.ENTERO, vol: 5, avgVol: 1 };
    gh.put('public/data/market.json', JSON.stringify(real));
    const p = await page({ gh, storage: { 'mtf.view': 'pinned' } });
    await p.route(`**${BASE}data/market.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(real) }));
    await p.goto(url);
    await p.waitForSelector('.row[data-sym="CDSL"] .vol-deliv');
    assert.match(await text(p, '.row[data-sym="CDSL"] .vol-deliv'), /^Vol 2\.3× · Deliv 69%$/);
    // Volume alone, with that session's delivery beside it: no high-delivery tag.
    assert.match(await text(p, '.row[data-sym="ENTERO"]'), /Vol 5\.0× · Deliv 40%/);
    assert.equal(await p.$('.row[data-sym="ENTERO"] .vol-deliv'), null);
    await p.click('.row[data-sym="CDSL"] .vol-deliv');
    await p.waitForSelector('#popover:not([hidden])');
    assert.match(await text(p, '#popover'), /High volume with high delivery .*2\.3× the usual volume and 69% of it delivered, against 51% usually/);
    await p.click('#popover [data-pop-close]');
    await p.click('.row[data-sym="CDSL"]', { position: { x: 30, y: 20 } });
    await p.waitForSelector('#sheet[open]');
    await p.click('[data-sheet-tab="market"]');
    assert.match(await text(p, '#sheet'), /Volume and delivery 2\.3× · 69%/);
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('the watchlist link opens the Watchlist; Share list and Download CSV', async () => {
    const gh = new FakeGitHub();
    gh.put('data/pins.json', JSON.stringify({ pins: ['ENTERO', 'CDSL'] }));
    const p = await page({ gh, storage: { 'mtf.view': 'all' } });
    await p.goto(`${url}#watchlist`);
    await p.waitForSelector('[data-wl-csv]');
    assert.equal(await p.getAttribute('[data-view="pinned"]', 'aria-selected'), 'true');
    const [dl] = await Promise.all([p.waitForEvent('download'), p.click('[data-wl-csv]')]);
    const csv = fs.readFileSync(await dl.path(), 'utf8').trim().split('\n');
    assert.equal(csv[0], 'Symbol,Name,Kotak MTF leverage,Rupeezy MTF leverage,Held');
    assert.deepEqual(csv.slice(1).map((r) => r.split(',')[0]), ['CDSL', 'ENTERO']);
    await p.evaluate(() => { delete navigator.share; navigator.clipboard.writeText = async (t) => { window.__copied = t; }; });
    await p.click('[data-wl-share]');
    await p.waitForFunction(() => window.__copied);
    assert.match(await p.evaluate(() => window.__copied), /#watchlist$/);
    await noOverflow(p);
    assert.deepEqual(errorsOf.get(p), []);
    await p.context().close();
  });

  await scenario('closed trades: one row per stock with its trades inside', async () => {
    const t = (id, sym, broker, qty, buy, sell, pnl) => ({ id, sym, broker, qty, buy, sell, buyDate: daysAgo(9), sellDate: daysAgo(2), lev: 4, charges: 40, interest: 20, pnl, own: qty * buy / 4 });
    const gh = new FakeGitHub();
    const p = await page({ gh, storage: { 'mtf.positions': [MANUAL[0]], 'mtf.posView': { mode: 'closed', sort: 'risk' }, 'mtf.closedPeriod': 'all',
      'mtf.closed': [t('1', 'CDSL', 'kotak', 100, 1300, 1400, 9940), t('2', 'CDSL', 'rupeezy', 50, 1300, 1250, -2560), t('3', 'BSE', 'kotak', 10, 3000, 3100, 940)] } });
    await p.goto(url);
    await p.waitForSelector('.cl-group');
    assert.equal((await p.$$('.cl-group')).length, 2);
    assert.match(await text(p, '[data-posmode="closed"]'), /^Closed 2$/, 'tab counts stocks');
    assert.match(await text(p, '.ps-count'), /2 stocks · 3 trades/);
    const cdsl = await text(p, '[data-cl-group="CDSL"]');
    assert.match(cdsl, /^CDSL .*\+₹7,380 \+3\.8% on total Kotak \+ Rupeezy 2 trades, 1 won 150 shares 7 days held avg/);
    assert.equal((await p.$$('[data-cl-group="CDSL"] .cl-trade')).length, 2);
    assert.equal(await p.$eval('[data-cl-group="CDSL"]', (d) => d.open), false, 'collapsed until tapped');
    await p.click('[data-cl-group="CDSL"] > summary');
    assert.match(await text(p, '[data-cl-group="CDSL"] .cl-trades'), /Kotak 4× · 100 @ ₹1,300 → ₹1,400.*Rupeezy 4× · 50 @ ₹1,300 → ₹1,250/);
    await noOverflow(p);
    await shot(p, 'closed-grouped-phone');
    await p.context().close();
  });

  await scenario('booked returns by period: Closed tab and Details', async () => {
    const trade = (id, sym, buyDate, sellDate, pnl) => ({ id, sym, broker: 'kotak', qty: 10, buy: 1000, sell: 1000 + pnl / 10, buyDate, sellDate, lev: 4, charges: 50, interest: 20, pnl, own: 2500 });
    const closedList = [
      trade('a', 'CDSL', daysAgo(5), TODAY, 1000), // this week
      trade('b', 'BSE', daysAgo(420), daysAgo(400), -300), // over a year ago: an earlier financial year
    ];
    const gh = new FakeGitHub();
    const p = await page({ gh, storage: { 'mtf.positions': [MANUAL[0]], 'mtf.closed': closedList, 'mtf.pnlStart': 5000, 'mtf.posView': { mode: 'closed', sort: 'risk' } } });
    await p.goto(url);
    await p.waitForSelector('.cl-periods');
    // All time by default: both trades, with the dates they span.
    assert.match(await text(p, '.ps'), /^Realised P&L, all time\s*\d+ \w+ to \d+ \w+\s*\+₹700 .*2 trades .*Won 1 of 2 Held on average 13 days/);
    await p.click('[data-period="week"]');
    await p.waitForTimeout(200);
    assert.match(await text(p, '.ps'), /^Realised P&L, this week\s*\d+ \w+ to \d+ \w+\s*\+₹1,000 .*1 trade\b/);
    assert.equal((await p.$$('.cl-group')).length, 1);
    await p.click('[data-period="fy"]');
    await p.waitForTimeout(200);
    assert.equal((await p.$$('.cl-group')).length, 1, 'a sale 400 days ago is in an earlier financial year');
    // Details uses the same period; the undated "earlier" P&L counts only in All time.
    await p.click('[data-posmode="details"]');
    await p.waitForSelector('.kvc');
    assert.match(await text(p, '.kvc'), /Realised P&L, this fy 1 trade sold \d+ \w+ to \d+ \w+ \+₹1,000$/);
    await p.click('.dt [data-period="all"]');
    await p.waitForTimeout(200);
    assert.match(await text(p, '.kvc'), /Realised P&L, all time \+₹700 booked here, \+₹5,000 earlier edit, \d+ \w+ to \d+ \w+ \+₹5,700$/);
    await p.context().close();
  });

  await scenario('an expired GitHub token is called out at the top, with a new-token link; pasting one fixes it', async () => {
    const gh = new FakeGitHub();
    const snap = snapshot({ kotak: [['CDSL', 300, 1302]], rupeezy: [['ENTERO', 100, 2000]] });
    snap.brokers.rupeezy = { ...snap.brokers.rupeezy, ok: false, error: 'Rupeezy session expired. Tap Connect Rupeezy on the site' };
    gh.put('data/broker.enc.json', await encrypt(snap));
    gh.badTokens.add('tok');
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL, 'mtf.rupeezyApp': 'APP1' } });
    await p.goto(url);
    await p.waitForSelector('.tok-bad');
    assert.match(await text(p, '.tok-bad'), /^Your GitHub token has expired or was revoked.*Refresh, the Rupeezy sign-in and syncing your positions can’t save.*Make a new token Paste token$/);
    const href = await p.getAttribute('.tok-bad a', 'href');
    assert.match(href, /^https:\/\/github\.com\/settings\/personal-access-tokens\/new\?.*contents=write.*actions=write/);
    // Signing in to Rupeezy with a dead token would lose the sign-in: blocked with a reason.
    await settle(p, 2500);
    await p.click('.acct-chip[data-connect-rupeezy]');
    await p.waitForTimeout(300);
    assert.ok(!/flow\.rupeezy/.test(p.url()), 'stays on the site');
    assert.match(await text(p, '#toast'), /Replace the GitHub token first/);
    // A new token pasted: the banner goes.
    p.nextPrompt = 'tok2';
    await p.click('.tok-bad [data-connect]');
    await p.waitForTimeout(1500);
    assert.equal(await p.$('.tok-bad'), null);
    assert.equal(await p.evaluate(() => JSON.parse(localStorage.getItem('mtf.ghToken'))), 'tok2');
    await p.context().close();
  });

  await scenario('manual position with "spare margin first", edit cash, record a sale', async () => {
    const gh = new FakeGitHub();
    const p = await page({ gh, storage: { 'mtf.positions': [MANUAL[0]], 'mtf.view': 'pinned' } });
    await p.goto(url);
    await p.waitForSelector('.row');
    await p.fill('#q', 'NUVAMA');
    await p.click('.row[data-sym="NUVAMA"]');
    await p.click('[data-sheet-tab="position"]');
    await p.waitForSelector('#pos-qty');
    await p.selectOption('#pos-broker', 'kotak');
    await p.fill('#pos-qty', '50');
    await p.fill('#pos-price', '1900');
    await p.selectOption('#pos-paid', 'spare');
    await p.click('[data-pos-save]');
    await settle(p, 600);
    let nuv = (await positions(p)).find((x) => x.sym === 'NUVAMA');
    assert.equal(nuv.cash, 0, 'spare margin first: CDSL gain covers it');
    p.nextPrompt = '10000';
    await p.click('.pr[data-sym="NUVAMA"] .pr-more summary, .sheet .pr .pr-more summary');
    await p.click('.sheet .pr [data-cash-edit]');
    await settle(p, 300);
    nuv = (await positions(p)).find((x) => x.sym === 'NUVAMA');
    assert.equal(nuv.cash, 10000);
    await p.context().close();
  });

  await scenario('Remove all positions saves a backup first', async () => {
    const gh = new FakeGitHub();
    const p = await page({ gh, storage: { 'mtf.positions': MANUAL } });
    await p.goto(url);
    await p.waitForSelector('.manage');
    await p.click('.manage > summary');
    await p.click('#pos-clear');
    await p.waitForSelector('.clear-sheet');
    const [dl] = await Promise.all([p.waitForEvent('download'), p.click('[data-clear="export"]')]);
    const saved = JSON.parse(fs.readFileSync(await dl.path(), 'utf8'));
    assert.equal(saved.positions.length, 2);
    assert.equal((await positions(p)).length, 0);
    await p.context().close();
  });

  await scenario('alerts sheet: level filter and Today grouping', async () => {
    const gh = new FakeGitHub();
    const p = await page({ gh, storage: { 'mtf.view': 'pinned' } });
    const now = new Date(clock()).toISOString();
    await p.route(`**${BASE}data/alerts.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify([
      { symbol: 'CDSL', name: 'CDSL', level: 'alert', text: 'Entered ST-ASM II', link: null, at: now },
      { symbol: 'ENTERO', name: 'Entero', level: 'good', text: 'At a 52-week high', link: null, at: now },
    ]) }));
    await p.goto(url);
    await p.waitForSelector('#bell');
    await settle(p, 800);
    await p.click('#bell');
    await p.waitForSelector('.al');
    assert.match(await text(p, '.al-day'), /^Today/);
    await p.click('[data-alert-level="alert"]');
    await p.waitForTimeout(200);
    assert.equal((await p.$$('.al-line')).length, 1);
    await p.context().close();
  });

  await scenario('buy dates follow the broker session; per-stock check against the broker', async () => {
    const prevDay = (iso) => { const d = new Date(`${iso}T00:00:00Z`); do d.setUTCDate(d.getUTCDate() - 1); while ([0, 6].includes(d.getUTCDay())); return d.toISOString().slice(0, 10); };
    // A lot an older version added from a 3 AM sync, dated that calendar day: it belongs to the session before.
    const made = Date.parse(`${TODAY}T03:00:00+05:30`);
    const misdated = { id: `${made.toString(36)}abcde`, sym: 'NUVAMA', broker: 'kotak', qty: 50, price: 1900, date: TODAY, lev: 3, src: 'broker', cash: 0 };
    // ENTERO here at ₹1,900 while Rupeezy says ₹2,000: 5% apart.
    const ent = { ...MANUAL[1], price: 1900 };
    const gh = new FakeGitHub();
    gh.put('data/broker.enc.json', await encrypt(snapshot({
      kotak: [['CDSL', 300, 1302], ['NUVAMA', 50, 1900]],
      rupeezy: [['ENTERO', 100, 2000], ['ANANDRATHI', 20, 3000]],
    })));
    const p = await page({ gh, storage: { 'mtf.positions': [MANUAL[0], misdated, ent] } });
    await p.goto(url);
    await p.waitForSelector('.accts');
    await settle(p, 4000);
    const list = await positions(p);
    assert.equal(list.find((x) => x.id === misdated.id).date, prevDay(TODAY), 'misdated lot moved to the session before');
    // ANANDRATHI shows up without a fill in Rupeezy's day positions: bought before today's session.
    assert.equal(list.find((x) => x.sym === 'ANANDRATHI').date, prevDay(TODAY));
    // Rupeezy card flags ENTERO even while collapsed; opening it lists the difference with a fix.
    assert.match(await text(p, '[data-acct-card="rupeezy"]'), /1 stock differ from Rupeezy/);
    assert.doesNotMatch(await text(p, '[data-acct-card="kotak"]'), /differ/);
    await p.click('[data-acct-toggle="rupeezy"]');
    assert.match(await text(p, '[data-acct-card="rupeezy"] .acct-check'), /1 of 2 differ from Rupeezy ENTERO Rupeezy: 100 at ₹2,000; here: 100 at ₹1,900 Use Rupeezy's/);
    await p.click('[data-use-avg="rupeezy:ENTERO"]');
    await p.waitForTimeout(300);
    assert.equal((await positions(p)).find((x) => x.sym === 'ENTERO').price, 2000);
    assert.match(await text(p, '[data-acct-card="rupeezy"]'), /All 2 stocks match Rupeezy's quantities and averages/);
    await p.click('[data-acct-toggle="kotak"]');
    assert.match(await text(p, '[data-acct-card="kotak"]'), /All 2 stocks match Kotak's quantities and averages/);
    await p.context().close();
  });

  await scenario('alerts, portfolio only: a broker alert counts only where you hold the stock', async () => {
    const gh = new FakeGitHub();
    const p = await page({ gh, storage: { 'mtf.view': 'pinned', 'mtf.positions': MANUAL } }); // CDSL at Kotak, ENTERO at Rupeezy
    const t = (min) => new Date(clock() - min * 60000).toISOString();
    await p.route(`**${BASE}data/alerts.json`, (r) => r.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify([
      { symbol: 'CDSL', name: 'CDSL', level: 'watch', text: 'Rupeezy leverage cut 4.1× → 4.0×: you need more margin', link: null, at: t(30) },
      { symbol: 'CDSL', name: 'CDSL', level: 'watch', text: 'Kotak Neo leverage cut 4.0× → 3.5×: you need more margin', link: null, at: t(20) },
      { symbol: 'ENTERO', name: 'Entero', level: 'good', text: 'At a 52-week high', link: null, at: t(10) },
      { symbol: 'TCS', name: 'TCS', level: 'info', text: 'Volume 3× the usual', link: null, at: t(5) },
    ]) }));
    await p.goto(url);
    await p.waitForSelector('#bell');
    await settle(p, 800);
    await p.click('#bell');
    await p.waitForSelector('.al');
    assert.match(await text(p, '[data-alert-filter="portfolio"]'), /Portfolio only 2/);
    await p.click('[data-alert-filter="portfolio"]');
    await p.waitForTimeout(200);
    const lines = await p.$$eval('.al-line .al-text', (els) => els.map((e) => e.textContent));
    assert.deepEqual(lines, ['At a 52-week high', 'Kotak Neo leverage cut 4.0× → 3.5×: you need more margin']);
    assert.match(await text(p, '.al-held'), /^Held at Rupeezy$/);
    await p.click('[data-alert-filter="all"]');
    await p.waitForTimeout(200);
    assert.equal((await p.$$('.al-line')).length, 4);
    await p.context().close();
  });

  for (const [w, h, tag] of [[360, 780, 'small-phone'], [430, 932, 'large-phone'], [1280, 900, 'desktop']]) {
    await scenario(`layout at ${w}px: no sideways scroll, no errors`, async () => {
      const gh = await seededSync();
      for (const view of ['positions', 'details', 'closed', 'pinned', 'all']) {
        const mode = ['details', 'closed'].includes(view) ? view : 'open';
        const p = await page({ gh, width: w, height: h, storage: { 'mtf.positions': MANUAL, 'mtf.view': ['details', 'closed'].includes(view) ? 'positions' : view, 'mtf.posView': { mode, sort: 'risk' } } });
        await p.goto(url);
        await p.waitForSelector(view === 'positions' || view === 'details' ? '.hero' : view === 'closed' ? '.pr-modes' : '.row');
        await settle(p, 2500);
        await noOverflow(p);
        if (view === 'positions') {
          // Flags on holding rows wrap onto their own line: none may be cut off.
          const clipped = await p.$$eval('.hr', (rows) => rows.flatMap((r) => {
            const box = r.getBoundingClientRect();
            return [...r.querySelectorAll('.flag')].filter((f) => {
              const b = f.getBoundingClientRect();
              return f.scrollWidth > f.clientWidth + 1 || b.right > box.right + 1 || b.left < box.left - 1;
            }).map((f) => `${r.dataset.openPos}: ${f.textContent}`);
          }));
          assert.deepEqual(clipped, [], `clipped flags: ${clipped}`);
        }
        await shot(p, `${view}-${tag}`);
        assert.deepEqual(errorsOf.get(p), []);
        await p.context().close();
      }
    });
  }

  await browser.close();
  server.close();
  const failed = results.filter((r) => r[1] !== 'ok');
  console.log(`\n${results.length - failed.length} passed, ${failed.length} failed. Screenshots: ${path.relative(ROOT, SHOTS)}/`);
  process.exit(failed.length ? 1 : 0);
}

run().catch((e) => { console.error(e); process.exit(1); });
