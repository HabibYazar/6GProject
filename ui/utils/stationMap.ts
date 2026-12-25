/**
 * Pure helpers for the station map (NetworkMap): cell colours, sector wedges,
 * coverage rasterisation and per-cell coverage statistics. No Leaflet, no DOM
 * except the canvas the raster is drawn into, so the maths can be tested alone.
 */
import type { BaseStation, RemPoint } from '@/types/nsg';
import { rsrpToRgb } from '@/utils/heatmapRender';

/** The engine numbers mmWave cells from 2 (1 is the LTE anchor):
 *  engine cell id = index in config.base_stations + CELL_BASE. */
export const CELL_BASE = 2;

/** Distinct, dark-background-friendly colours, one per cell in config order. */
export const CELL_PALETTE = [
  '#14b8a6', '#f59e0b', '#a78bfa', '#38bdf8', '#f43f5e',
  '#84cc16', '#f97316', '#e879f9', '#22d3ee', '#facc15',
  '#60a5fa', '#fb7185', '#4ade80', '#c084fc', '#fdba74', '#2dd4bf',
];

export const cellColor = (index: number) =>
  CELL_PALETTE[((index % CELL_PALETTE.length) + CELL_PALETTE.length) % CELL_PALETTE.length];

/** Config index of an engine cell id, or -1 when it is not one of ours. */
export const engineCellToIndex = (cell: number | null | undefined, nCells: number) => {
  if (cell == null) return -1;
  const i = cell - CELL_BASE;
  return i >= 0 && i < nCells ? i : -1;
};

/** Does this cell radiate in one direction (so a sector wedge means something)? */
export function isDirectional(bs: BaseStation): boolean {
  const a = bs.radio.antenna;
  if (!a || a.type === 'isotropic') return false;
  const bw = a.horizontal_beamwidth_deg || 65;
  return bw < 360;
}

/**
 * Sector wedge in scenario metres: apex at the cell, opening `beamwidth`
 * degrees around `azimuth` (0 = North, clockwise, as in the schema).
 */
export function sectorPolygonMeters(
  x: number, y: number, azimuthDeg: number, beamwidthDeg: number, radiusM: number, steps = 16,
): { x: number; y: number }[] {
  const bw = Math.max(5, Math.min(359, beamwidthDeg));
  const pts = [{ x, y }];
  for (let i = 0; i <= steps; i++) {
    const deg = azimuthDeg - bw / 2 + (bw * i) / steps;
    const r = (deg * Math.PI) / 180;
    pts.push({ x: x + radiusM * Math.sin(r), y: y + radiusM * Math.cos(r) });
  }
  return pts;
}

// ── Colour scales ─────────────────────────────────────────────────────────────

export const SINR_MIN_DB = -5;
export const SINR_MAX_DB = 25;

/** SINR → red (unusable) … yellow … green (excellent). */
export function sinrToRgb(sinr: number): readonly [number, number, number] {
  const t = Math.max(0, Math.min(1, (sinr - SINR_MIN_DB) / (SINR_MAX_DB - SINR_MIN_DB)));
  const stops: [number, readonly [number, number, number]][] = [
    [0, [239, 68, 68]], [0.35, [234, 179, 8]], [1, [34, 197, 94]],
  ];
  for (let i = 1; i < stops.length; i++) {
    const [t1, c1] = stops[i];
    const [t0, c0] = stops[i - 1];
    if (t <= t1) {
      const k = (t - t0) / (t1 - t0);
      return [c0[0] + (c1[0] - c0[0]) * k, c0[1] + (c1[1] - c0[1]) * k, c0[2] + (c1[2] - c0[2]) * k];
    }
  }
  return stops[stops.length - 1][1];
}

const hexToRgb = (hex: string): [number, number, number] => {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
};

export type CoverageMode = 'rsrp' | 'sinr' | 'server';

/** Below this RSRP a UE is out of coverage; the best-server view fades it out. */
export const RSRP_FLOOR_DBM = -120;

export interface CoverageGrid {
  xs: number[];
  ys: number[];
  /** Grid spacing (m), for placing the raster half a cell outside the points. */
  step: number;
  /** Lookup by `${x},${y}`. */
  at: Map<string, RemPoint>;
}

export function coverageGrid(points: RemPoint[]): CoverageGrid | null {
  if (!points.length) return null;
  const xs = [...new Set(points.map(p => p.x))].sort((a, b) => a - b);
  const ys = [...new Set(points.map(p => p.y))].sort((a, b) => a - b);
  const step = xs.length > 1 ? xs[1] - xs[0] : ys.length > 1 ? ys[1] - ys[0] : 25;
  const at = new Map(points.map(p => [`${p.x},${p.y}`, p]));
  return { xs, ys, step, at };
}

/** RGBA for one coverage point in the given mode (alpha 0 = draw nothing). */
export function coverageRgba(
  p: RemPoint, mode: CoverageMode, cellIndex: Map<string, number>,
): [number, number, number, number] {
  if (mode === 'rsrp') {
    const [r, g, b] = rsrpToRgb(p.rsrp);
    return [r, g, b, 255];
  }
  if (mode === 'sinr') {
    if (p.sinr == null) return [0, 0, 0, 0];
    const [r, g, b] = sinrToRgb(p.sinr);
    return [r, g, b, 255];
  }
  const i = p.cell != null ? cellIndex.get(p.cell) : undefined;
  if (i == null) return [0, 0, 0, 0];
  const [r, g, b] = hexToRgb(cellColor(i));
  // Fade the best-server colour where the signal is weak, so the edge of
  // coverage reads as an edge and not as a confident boundary.
  const a = Math.round(255 * Math.max(0.15, Math.min(1, (p.rsrp - RSRP_FLOOR_DBM) / 30)));
  return [r, g, b, a];
}

/**
 * Rasterise the coverage grid into a canvas, one pixel per grid point, North
 * up (row 0 = largest y). Returns the canvas and the metre bounds the image
 * covers (half a step beyond the outermost points).
 */
export function renderCoverage(
  grid: CoverageGrid, mode: CoverageMode, cells: BaseStation[],
): { canvas: HTMLCanvasElement; bounds: { xMin: number; xMax: number; yMin: number; yMax: number } } {
  const cellIndex = new Map(cells.map((c, i) => [c.id, i]));
  const { xs, ys, step, at } = grid;
  const canvas = document.createElement('canvas');
  canvas.width = xs.length;
  canvas.height = ys.length;
  const ctx = canvas.getContext('2d');
  if (ctx) {
    const img = ctx.createImageData(xs.length, ys.length);
    for (let j = 0; j < ys.length; j++) {
      const row = ys.length - 1 - j;
      for (let i = 0; i < xs.length; i++) {
        const p = at.get(`${xs[i]},${ys[j]}`);
        if (!p) continue;
        const [r, g, b, a] = coverageRgba(p, mode, cellIndex);
        const o = (row * xs.length + i) * 4;
        img.data[o] = r; img.data[o + 1] = g; img.data[o + 2] = b; img.data[o + 3] = a;
      }
    }
    ctx.putImageData(img, 0, 0);
  }
  const h = step / 2;
  return {
    canvas,
    bounds: { xMin: xs[0] - h, xMax: xs[xs.length - 1] + h, yMin: ys[0] - h, yMax: ys[ys.length - 1] + h },
  };
}

export interface CellCoverageStats {
  /** Share of the coverage grid this cell serves best, 0–100. */
  sharePct: number;
  /** Mean SINR over the points it serves, dB (null if it serves none). */
  meanSinr: number | null;
  /** Share of its points with SINR below 0 dB (cell-edge trouble), 0–100. */
  poorPct: number | null;
}

export function cellCoverageStats(points: RemPoint[]): Map<string, CellCoverageStats> {
  const acc = new Map<string, { n: number; sum: number; poor: number; ns: number }>();
  for (const p of points) {
    if (p.cell == null) continue;
    const a = acc.get(p.cell) ?? { n: 0, sum: 0, poor: 0, ns: 0 };
    a.n += 1;
    if (p.sinr != null) { a.sum += p.sinr; a.ns += 1; if (p.sinr < 0) a.poor += 1; }
    acc.set(p.cell, a);
  }
  const total = points.length || 1;
  const out = new Map<string, CellCoverageStats>();
  for (const [id, a] of acc) {
    out.set(id, {
      sharePct: (100 * a.n) / total,
      meanSinr: a.ns ? a.sum / a.ns : null,
      poorPct: a.ns ? (100 * a.poor) / a.ns : null,
    });
  }
  return out;
}

/** What the coverage was computed for; a change means the overlay is stale. */
export function coverageSignature(cfg: {
  base_stations: BaseStation[]; buildings: unknown[]; area: unknown;
}): string {
  return JSON.stringify([
    cfg.base_stations.map(b => [b.id, b.position, b.radio]),
    cfg.buildings, cfg.area,
  ]);
}
