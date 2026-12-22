/* Kotak Neo market-data websocket, "native_batch" protocol (Kotak's Market Data WebSocket developer guide).
   Control messages are JSON text; ticks arrive as binary frames, each a batch of little-endian packed packets
   that start with their own uint16 length. Prices are integers to divide by the exchange's divider (from the
   auth reply). Only what the site uses is decoded: index and depth rows are skipped. */

export interface KTick {
  exch: number; // exchange enum, 1 = nse_cm
  token: number;
  ltp: number;
  open?: number;
  high?: number;
  low?: number;
  close?: number; // previous close
  volume?: number;
  chgPct?: number;
  hi52?: number;
  lo52?: number;
  upper?: number;
  lower?: number;
}

export const EXCHANGES = ['none', 'nse_cm', 'nse_fo', 'cde_fo', 'nse_com', 'bse_cm', 'bse_fo', 'bse_cd', 'bse_co', 'mcx_fo', 'ncd_co'];

// { nse_cm: { divider: 100 }, … } from the 1117/1119 reply, keyed by the enum the binary header carries.
export function dividersFrom(exchanges: Record<string, { divider?: number }> | undefined): Map<number, number> {
  const out = new Map<number, number>();
  for (const [name, v] of Object.entries(exchanges ?? {})) {
    const i = EXCHANGES.indexOf(name);
    if (i > 0 && v?.divider) out.set(i, v.divider);
  }
  return out;
}

const u64 = (v: DataView, o: number) => Number(v.getBigUint64(o, true));

export function parseFrame(buf: ArrayBuffer, dividers: Map<number, number>): KTick[] {
  const v = new DataView(buf);
  const out: KTick[] = [];
  let off = 0;
  while (off + 2 <= buf.byteLength) {
    const size = v.getUint16(off, true);
    if (size < 9 || off + size > buf.byteLength) break; // a truncated tail
    const code = v.getUint16(off + 2, true);
    const exch = v.getInt8(off + 4);
    const level = v.getUint8(off + 5);
    const d = dividers.get(exch) ?? 100;
    if (code === 7208 && level === 1 && size >= 54) {
      // Mini touch line: LTP and change only (its close is sent unscaled, so it isn't used).
      out.push({ exch, token: v.getUint32(off + 9, true), ltp: v.getUint32(off + 21, true) / d, chgPct: v.getInt32(off + 37, true) / 100 });
    } else if (code === 7208 && (level === 2 || level === 4 || level === 8) && size >= 144) {
      const p = (o: number) => v.getUint32(off + o, true) / d;
      out.push({
        exch, token: v.getUint32(off + 9, true),
        volume: u64(v, off + 29),
        open: p(53), close: p(57), high: p(61), low: p(65), ltp: p(69),
        chgPct: v.getInt32(off + 99, true) / 100,
        upper: p(119), lower: p(123), hi52: p(127), lo52: p(131),
      });
    }
    off += size;
  }
  return out;
}
