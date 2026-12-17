/* Tax P&L statements (.xlsx) from Kotak Neo and Rupeezy: the closed trades of a period, with each one's buy and
   sell dates, quantity, prices and charges. They replace the closed trades recorded here for that period.

   Kotak  "Tax P&L" sheet: one row per sale. Buy and sell amounts include every charge but STT; taking the charge
          columns back out gives the trade prices. Stocks are named by company and ISIN (mapped to NSE symbols
          with public/data/isin.json). Derivatives rows are skipped.
   Rupeezy "Equity Trade Exits" sheet: one row per part of an exit (often many small rows), under Intraday, Short
          Term, Long Term and Non-Equity headings; rows of the same buy and sell are merged into one trade.
   Neither has MTF interest, so the site keeps estimating that. Nothing else from the files is kept.

   An .xlsx is a zip of XML files: read here with the browser's own deflate support, no library. */

export type TaxBroker = 'kotak' | 'rupeezy';
export type Cell = string | number | null;

export interface TaxTrade {
  sym: string | null; // NSE symbol; null when the name couldn't be matched
  name: string;
  qty: number;
  buy: number; // trade price, without charges
  sell: number;
  buyDate: string; // YYYY-MM-DD
  sellDate: string;
  charges: number; // every charge, STT included
  gross: number; // (sell - buy) x qty
  intraday: boolean;
  parts: Record<string, number>; // charges by kind (CHARGE_KINDS)
}

// Account debits outside the trades (Rupeezy's "Other Debits and Credits"): DP, pledge and maintenance charges.
export interface TaxDebit { d: string; kind: string; amount: number }

export interface TaxReport { broker: TaxBroker; from: string; to: string; trades: TaxTrade[]; skipped: number; debits: TaxDebit[] }

// Charge kinds, the same for both brokers. Kotak lumps exchange, SEBI and stamp duty into "Misc.", so they share one.
export const CHARGE_KINDS = ['Brokerage', 'STT', 'Exchange, SEBI & stamp duty', 'GST', 'DP & pledge', 'Other'] as const;
const addPart = (parts: Record<string, number>, kind: string, v: number) => {
  if (Number.isFinite(v) && v) parts[kind] = (parts[kind] ?? 0) + v;
};

/* ---------- .xlsx ---------- */

async function inflate(data: Uint8Array): Promise<Uint8Array> {
  const stream = new Blob([data as Uint8Array<ArrayBuffer>]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

// The files of a zip archive, by name.
async function unzip(buf: ArrayBuffer): Promise<Map<string, Uint8Array>> {
  const v = new DataView(buf);
  const bytes = new Uint8Array(buf);
  let eocd = -1;
  for (let i = buf.byteLength - 22; i >= Math.max(0, buf.byteLength - 65557); i--) {
    if (v.getUint32(i, true) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd < 0) throw new Error('not a zip file');
  const count = v.getUint16(eocd + 10, true);
  let p = v.getUint32(eocd + 16, true);
  const out = new Map<string, Uint8Array>();
  const dec = new TextDecoder();
  for (let n = 0; n < count; n++) {
    if (v.getUint32(p, true) !== 0x02014b50) throw new Error('bad zip directory');
    const method = v.getUint16(p + 10, true);
    const size = v.getUint32(p + 20, true);
    const nameLen = v.getUint16(p + 28, true);
    const extraLen = v.getUint16(p + 30, true);
    const commentLen = v.getUint16(p + 32, true);
    const local = v.getUint32(p + 42, true);
    const name = dec.decode(bytes.subarray(p + 46, p + 46 + nameLen));
    const start = local + 30 + v.getUint16(local + 26, true) + v.getUint16(local + 28, true);
    const raw = bytes.subarray(start, start + size);
    if (method === 0) out.set(name, raw);
    else if (method === 8) out.set(name, await inflate(raw));
    p += 46 + nameLen + extraLen + commentLen;
  }
  return out;
}

const xml = (b: Uint8Array | undefined) => (b ? new DOMParser().parseFromString(new TextDecoder().decode(b), 'application/xml') : null);
const kids = (el: Element | Document, tag: string) => Array.from(el.getElementsByTagNameNS('*', tag));
const colIndex = (ref: string) => [...ref.replace(/\d+/g, '')].reduce((t, c) => t * 26 + c.charCodeAt(0) - 64, 0) - 1;

// Every sheet of a workbook as rows of cell values (text or number).
export async function readXlsx(buf: ArrayBuffer): Promise<Record<string, Cell[][]>> {
  const files = await unzip(buf);
  const wb = xml(files.get('xl/workbook.xml'));
  const rels = xml(files.get('xl/_rels/workbook.xml.rels'));
  if (!wb || !rels) throw new Error('not an Excel workbook');
  const target = new Map(kids(rels, 'Relationship').map((r) => [r.getAttribute('Id'), r.getAttribute('Target') ?? '']));
  const strings = kids(xml(files.get('xl/sharedStrings.xml')) ?? document, 'si').map((si) => kids(si, 't').map((t) => t.textContent ?? '').join(''));
  const out: Record<string, Cell[][]> = {};
  for (const sh of kids(wb, 'sheet')) {
    const rid = sh.getAttribute('r:id') ?? sh.getAttributeNS('http://schemas.openxmlformats.org/officeDocument/2006/relationships', 'id');
    const t = (target.get(rid) ?? '').replace(/^\//, '');
    const doc = xml(files.get(t.startsWith('xl/') ? t : `xl/${t}`));
    if (!doc) continue;
    const rows: Cell[][] = [];
    for (const row of kids(doc, 'row')) {
      const r: Cell[] = [];
      for (const c of kids(row, 'c')) {
        const i = colIndex(c.getAttribute('r') ?? 'A1');
        const type = c.getAttribute('t');
        const v = kids(c, 'v')[0]?.textContent ?? null;
        r[i] = type === 's' ? strings[Number(v)] ?? null
          : type === 'inlineStr' ? kids(c, 't').map((x) => x.textContent ?? '').join('')
          : type === 'str' || type === 'b' || v == null ? v
          : Number.isFinite(Number(v)) ? Number(v) : v;
      }
      rows[Number(row.getAttribute('r') ?? rows.length + 1) - 1] = Array.from(r, (x) => x ?? null);
    }
    out[sh.getAttribute('name') ?? t] = Array.from(rows, (x) => x ?? []);
  }
  return out;
}

/* ---------- statements ---------- */

const num = (v: Cell) => (typeof v === 'number' ? v : Number(String(v ?? '').replace(/[₹,\s]/g, '')));
const txt = (v: Cell) => String(v ?? '').trim();
function isoDate(v: Cell): string {
  const s = txt(v);
  let m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (m) return `${m[1]}-${m[2]}-${m[3]}`;
  m = s.match(/^(\d{1,2})[/-](\d{1,2})[/-](\d{4})/);
  if (m) return `${m[3]}-${m[2].padStart(2, '0')}-${m[1].padStart(2, '0')}`;
  if (typeof v === 'number' && v > 30000 && v < 80000) return new Date(Date.UTC(1899, 11, 30) + v * 86_400_000).toISOString().slice(0, 10);
  return '';
}
const r2 = (n: number) => Math.round(n * 100) / 100;
const r4 = (n: number) => Math.round(n * 10000) / 10000;
// Company names compared loosely: "Aarti Pharmalabs Ltd" = "Aarti Pharmalabs Limited".
export const normName = (s: string) => s.toLowerCase().replace(/&/g, ' and ').replace(/\b(the|ltd|limited|ltd\.)\b/g, ' ').replace(/[^a-z0-9]+/g, ' ').trim();

function kotak(sheets: Record<string, Cell[][]>, symbolOf: (name: string, isin: string) => string | null): TaxReport | null {
  const rows = sheets['Tax P&L'];
  if (!rows) return null;
  const h = rows.findIndex((r) => r.some((c) => txt(c) === 'Script Name'));
  if (h < 0) return null;
  const names = (r: Cell[] | undefined) => (r ?? []).map((c) => txt(c).toLowerCase());
  const top = names(rows[h]);
  const sub = names(rows[h + 1]);
  const at = (hdr: string[], ...keys: string[]) => hdr.findIndex((n) => keys.every((k) => n.includes(k)));
  const c = {
    name: at(top, 'script name'), type: at(top, 'security type'), isin: at(top, 'isin'),
    buyDate: at(top, 'buy date'), buyAmt: at(top, 'buy amt'), sellDate: at(top, 'sell date'), sellAmt: at(top, 'sell amt'),
    qty: at(top, 'qty'), gross: at(top, 'gross p&l'),
    buySTT: at(sub, 'buy stt'), buyTotal: at(sub, 'buy total'), sellSTT: at(sub, 'sell stt'), sellTotal: at(sub, 'sell total'),
    charges: at(sub, 'total charges'), buyGST: at(sub, 'buy gst'), buyBrok: at(sub, 'buy brokerage'), buyMisc: at(sub, 'buy misc'),
    sellGST: at(sub, 'sell gst'), sellBrok: at(sub, 'sell brokerage'), sellMisc: at(sub, 'sell misc'),
  };
  if (Object.values(c).some((i) => i < 0)) return null;
  const period = rows.flat().map(txt).find((s) => /From\s*:\s*\d{4}-\d{2}-\d{2}\s*To\s*:\s*\d{4}-\d{2}-\d{2}/i.test(s)) ?? '';
  const [, from = '', to = ''] = period.match(/(\d{4}-\d{2}-\d{2}).*?(\d{4}-\d{2}-\d{2})/) ?? [];
  const trades: TaxTrade[] = [];
  let skipped = 0;
  for (const r of rows.slice(h + 2)) {
    if (/^derivatives/i.test(txt(r[0]))) break; // futures and options follow: not stock trades
    const qty = num(r[c.qty]);
    const buyDate = isoDate(r[c.buyDate]);
    const sellDate = isoDate(r[c.sellDate]);
    if (!(qty > 0) || !buyDate || !sellDate) continue;
    if (/FUT|OPT/i.test(txt(r[c.type]))) { skipped += 1; continue; }
    const buyCharges = num(r[c.buyTotal]) - num(r[c.buySTT]); // in the buy amount: all but STT
    const sellCharges = num(r[c.sellTotal]) - num(r[c.sellSTT]);
    const buy = (num(r[c.buyAmt]) - buyCharges) / qty;
    const sell = (num(r[c.sellAmt]) + sellCharges) / qty;
    const name = txt(r[c.name]);
    const parts: Record<string, number> = {};
    addPart(parts, 'Brokerage', num(r[c.buyBrok]) + num(r[c.sellBrok]));
    addPart(parts, 'STT', num(r[c.buySTT]) + num(r[c.sellSTT]));
    addPart(parts, 'Exchange, SEBI & stamp duty', num(r[c.buyMisc]) + num(r[c.sellMisc]));
    addPart(parts, 'GST', num(r[c.buyGST]) + num(r[c.sellGST]));
    trades.push({
      parts,
      sym: symbolOf(name, txt(r[c.isin])), name, qty, buy: r4(buy), sell: r4(sell), buyDate, sellDate,
      charges: r2(num(r[c.charges])), gross: r2(Number.isFinite(num(r[c.gross])) ? num(r[c.gross]) : (sell - buy) * qty),
      intraday: buyDate === sellDate,
    });
  }
  return { broker: 'kotak', from, to, trades, skipped, debits: [] };
}

function rupeezy(sheets: Record<string, Cell[][]>): TaxReport | null {
  const rows = sheets['Equity Trade Exits'];
  if (!rows) return null;
  const report = rows.find((r) => txt(r[0]) === 'Report Date');
  const [, from = '', to = ''] = txt(report?.[1] ?? null).match(/(\d{4}-\d{2}-\d{2}).*?(\d{4}-\d{2}-\d{2})/) ?? [];
  const merged = new Map<string, TaxTrade>();
  let hdr: string[] | null = null;
  let section = '';
  for (const r of rows) {
    const first = txt(r[0]);
    if (first === 'Symbol') { hdr = r.map((x) => txt(x).toLowerCase()); continue; }
    if (r.filter((x) => txt(x) !== '').length === 1) { section = first; continue; } // Intraday, Short Term (STCG), ...
    if (!hdr || /total$/i.test(first)) continue;
    const at = (k: string) => hdr!.findIndex((n) => n === k || n.startsWith(k));
    const qty = num(r[at('qty')]);
    const buyDate = isoDate(r[at('buy date')]);
    const sellDate = isoDate(r[at('sell date')]);
    if (!first || !(qty > 0) || !buyDate || !sellDate) continue;
    const from_ = hdr.findIndex((n) => n.startsWith('brokerage'));
    const charges = r.slice(from_).reduce<number>((t, x) => t + (Number.isFinite(num(x)) ? num(x) : 0), 0);
    const parts: Record<string, number> = {};
    hdr.forEach((n, i) => {
      if (i < from_) return;
      const kind = n.startsWith('brokerage') ? 'Brokerage' : n.includes('gst') ? 'GST' : n.includes('securities transaction') ? 'STT'
        : /sebi|exchange|stamp|ipft/.test(n) ? 'Exchange, SEBI & stamp duty' : 'Other';
      addPart(parts, kind, num(r[i]));
    });
    const buy = num(r[at('buy price')]);
    const sell = num(r[at('sell price')]);
    const key = [first, buyDate, sellDate, buy, sell].join('|');
    const o = merged.get(key);
    const gross = Number.isFinite(num(r[at('gross pnl')])) ? num(r[at('gross pnl')]) : (sell - buy) * qty;
    if (o) { o.qty += qty; o.charges += charges; o.gross += gross; for (const [k, v] of Object.entries(parts)) addPart(o.parts, k, v); }
    else merged.set(key, { sym: first.toUpperCase(), name: first, qty, buy, sell, buyDate, sellDate, charges, gross, parts, intraday: /intraday/i.test(section) || buyDate === sellDate });
  }
  const trades = [...merged.values()].map((t) => ({ ...t, charges: r2(t.charges), gross: r2(t.gross),
    parts: Object.fromEntries(Object.entries(t.parts).map(([k, v]) => [k, r2(v)])) }));
  // Account debits: DP on sale, pledge and unpledge, maintenance. Not part of any trade's charges.
  const debits: TaxDebit[] = [];
  for (const r of sheets['Other Debits and Credits'] ?? []) {
    const d = isoDate(r[0]);
    const amount = num(r[2]);
    if (!d || !Number.isFinite(amount) || !amount) continue;
    const n = txt(r[1]).toLowerCase();
    debits.push({ d, kind: /dp|pledge/.test(n) ? 'DP & pledge' : /maintenance|amc/.test(n) ? 'Account maintenance' : 'Other', amount: r2(amount) });
  }
  return { broker: 'rupeezy', from, to, trades, skipped: 0, debits };
}

/** A Kotak or Rupeezy tax P&L workbook, or null when the file isn't one. */
export async function parseTaxPnl(buf: ArrayBuffer, isinMap: Record<string, string>, names: { symbol: string; name: string }[]): Promise<TaxReport | null> {
  const sheets = await readXlsx(buf);
  const byName = new Map(names.map((s) => [normName(s.name), s.symbol]));
  const symbolOf = (name: string, isin: string) => isinMap[isin.trim()] ?? byName.get(normName(name)) ?? null;
  return kotak(sheets, symbolOf) ?? rupeezy(sheets);
}
