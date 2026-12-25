'use client';

/**
 * LiveNetworkOverlay — the abstract canvas while a live ns-O-RAN session runs.
 *
 * The design canvas is a static drawing: boxes where cells and UE groups were
 * put. When the real engine is running there is far more to show, and it is
 * all motion, so this draws it on one <canvas> animated with requestAnimationFrame:
 *
 *  - every real UE, gliding between the positions the engine streams (ticks
 *    arrive about once a second; jumping from one to the next reads as noise);
 *  - a link from each UE to its serving cell, in that cell's colour, with
 *    dashes flowing cell → UE at a speed that grows with the UE's throughput;
 *  - each cell pulsing at a rate and size set by its PRB load; a sleeping cell
 *    goes dim and still, a waking one blinks amber;
 *  - a flash on every handover: a burst at the UE and the old link fading out
 *    as the new one appears.
 *
 * Everything drawn comes from the live frame (ricRealKpm) and the config; it
 * invents nothing. Colours are the station map's (utils/stationMap.ts), so a
 * cell is the same colour on both views. Read-only and pointer-transparent;
 * the design nodes underneath stay editable.
 *
 * Rendered as a direct child of <ReactFlow>, like HeatmapOverlay, reading the
 * pan/zoom transform from React Flow's store.
 */

import { useEffect, useRef, useState } from 'react';
import { useStore, Panel } from 'reactflow';
import { shallow } from 'zustand/shallow';
import { simToCanvas } from '@/utils/flowMapper';
import { cellColor, engineCellToIndex } from '@/utils/stationMap';
import { useNSGStore } from '@/store/useNSGStore';
import type { NSGSimulationConfig, NsOranLiveFrame } from '@/types/nsg';

const viewportSelector = (s: { transform: [number, number, number]; width: number; height: number }) => ({
  tx: s.transform[0], ty: s.transform[1], zoom: s.transform[2], width: s.width, height: s.height,
});

/** How long a handover flash lasts, ms. */
const HO_MS = 1400;
/** World-px radius the links stop short of, so they don't cross the cell icon. */
const CELL_R = 22;

interface Track {
  from: { x: number; y: number };
  to: { x: number; y: number };
  t0: number;        // when the glide from `from` to `to` started
  dur: number;       // its length, ms (= the measured tick spacing)
  cell?: number;
  thp: number;
  slice?: string;
  sinr?: number;
}

interface Flash { imsi: number; fromCell: number; toCell: number; t0: number }

const lerp = (a: number, b: number, k: number) => a + (b - a) * k;
const ease = (k: number) => (k < 0 ? 0 : k > 1 ? 1 : k * (2 - k));

/** Where a UE is now on its glide, in world px. */
function posAt(tr: Track, now: number) {
  const k = ease((now - tr.t0) / tr.dur);
  return { x: lerp(tr.from.x, tr.to.x, k), y: lerp(tr.from.y, tr.to.y, k) };
}

function hexA(hex: string, a: number) {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a})`;
}

export default function LiveNetworkOverlay({ config }: { config: NSGSimulationConfig | null }) {
  const frame = useNSGStore(s => s.ricRealKpm) as NsOranLiveFrame | null;
  const { tx, ty, zoom, width, height } = useStore(viewportSelector, shallow);
  const canvasRef = useRef<HTMLCanvasElement>(null);

  // Animation state lives in refs: it changes 60 times a second and none of it
  // should re-render React.
  const tracks = useRef(new Map<number, Track>());
  const flashes = useRef<Flash[]>([]);
  const lastFrameAt = useRef<number | null>(null);
  const tickMs = useRef(1000);
  const view = useRef({ tx, ty, zoom, width, height });
  const cfgRef = useRef(config);
  const frameRef = useRef(frame);
  const [handovers, setHandovers] = useState(0);

  view.current = { tx, ty, zoom, width, height };
  cfgRef.current = config;
  frameRef.current = frame;

  // ── a new live frame: retarget every UE, detect handovers ──────────────────
  useEffect(() => {
    const ues = frame?.ues ?? [];
    if (!frame || !ues.length) {
      tracks.current.clear(); flashes.current = []; lastFrameAt.current = null; setHandovers(0);
      return;
    }
    const now = performance.now();
    // The glide lasts as long as the gap between frames, so a UE arrives as the
    // next position lands: continuous motion at whatever rate the engine runs.
    if (lastFrameAt.current != null) {
      tickMs.current = Math.max(250, Math.min(3000, 0.6 * tickMs.current + 0.4 * (now - lastFrameAt.current)));
    }
    lastFrameAt.current = now;

    const seen = new Set<number>();
    let hoNow = 0;
    for (const u of ues) {
      if (u.x == null || u.y == null) continue;
      seen.add(u.imsi);
      const target = simToCanvas(u.x, u.y);
      const prev = tracks.current.get(u.imsi);
      if (prev && prev.cell != null && u.cell != null && prev.cell !== u.cell) {
        flashes.current.push({ imsi: u.imsi, fromCell: prev.cell, toCell: u.cell, t0: now });
        hoNow += 1;
      }
      tracks.current.set(u.imsi, {
        from: prev ? posAt(prev, now) : target,
        to: target, t0: now, dur: tickMs.current,
        cell: u.cell, thp: u.thp_kbps ?? 0, slice: u.slice, sinr: u.sinr,
      });
    }
    for (const id of [...tracks.current.keys()]) if (!seen.has(id)) tracks.current.delete(id);
    if (hoNow) setHandovers(h => h + hoNow);
  }, [frame]);

  // ── the draw loop ──────────────────────────────────────────────────────────
  const live = !!frame?.ues?.length;
  useEffect(() => {
    if (!live) return;
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    const still = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches ?? false;
    let raf = 0;

    const draw = () => {
      raf = requestAnimationFrame(draw);
      const { tx, ty, zoom, width, height } = view.current;
      if (!width || !height) return;
      const dpr = window.devicePixelRatio || 1;
      if (canvas.width !== Math.round(width * dpr) || canvas.height !== Math.round(height * dpr)) {
        canvas.width = Math.round(width * dpr); canvas.height = Math.round(height * dpr);
        canvas.style.width = `${width}px`; canvas.style.height = `${height}px`;
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);
      ctx.translate(tx, ty);
      ctx.scale(zoom, zoom);

      const now = performance.now();
      const t = still ? 0 : now / 1000;
      const cfg = cfgRef.current;
      const bss = cfg?.base_stations ?? [];
      const cellPx = bss.map(b => simToCanvas(b.position.x, b.position.y));
      const px = 1 / zoom;   // one screen pixel in world units: keeps strokes crisp at any zoom
      const fr = frameRef.current;
      const stateOf = new Map((fr?.cells ?? []).map(c => [c.cell, c]));

      // 1. cells: load pulse / sleep state, under everything else.
      //
      // Co-sited sectors share one point, so full rings would pile up and one
      // sector's sleep would dim its awake neighbours. Each cell draws on its
      // own ARC instead: around its azimuth when direction is real in the
      // engine, else an equal slice of the circle. A lone omni cell gets the
      // whole circle.
      const inert = (cfg?.settings?.antenna_element ?? 'isotropic') === 'isotropic';
      const site = new Map<string, number[]>();
      bss.forEach((b, i) => {
        const k = `${Math.round(b.position.x)},${Math.round(b.position.y)}`;
        site.set(k, [...(site.get(k) ?? []), i]);
      });
      bss.forEach((b, i) => {
        const c = cellPx[i];
        const group = site.get(`${Math.round(b.position.x)},${Math.round(b.position.y)}`) ?? [i];
        const n = group.length;
        const a = b.radio.antenna;
        const directional = !inert && a && a.type !== 'isotropic';
        // Arc centre, as a compass bearing (0 = North, clockwise) …
        const bearing = directional ? a.azimuth_deg : (360 * group.indexOf(i)) / n;
        const span = n === 1 ? (directional ? Math.min(300, (a.horizontal_beamwidth_deg || 65) * 1.6) : 360)
                             : (360 / n) * 0.86;
        // … and in canvas radians (0 = +x, clockwise because y points down).
        const mid = ((bearing - 90) * Math.PI) / 180;
        const half = (span * Math.PI) / 360;
        const arc = (r: number) => { ctx.beginPath(); ctx.arc(c.x, c.y, r, mid - half, mid + half); };
        const at = (r: number) => ({ x: c.x + r * Math.cos(mid), y: c.y + r * Math.sin(mid) });
        const lc = stateOf.get(i + 2);
        const color = cellColor(i);
        const label = (text: string, fill: string) => {
          ctx.font = `bold ${10 * px}px ui-monospace, monospace`;
          const w = ctx.measureText(text).width;
          const p = span >= 359 ? { x: c.x + CELL_R + 2, y: c.y + CELL_R + 12 } : at(Math.max(CELL_R + 30, 52 * px));
          // Grow away from the site: left-anchored on the right side, right-
          // anchored on the left, centred above and below.
          const cx = Math.cos(mid);
          const x = span >= 359 || cx > 0.3 ? p.x : cx < -0.3 ? p.x - w : p.x - w / 2;
          ctx.fillStyle = 'rgba(9,9,11,0.75)';
          ctx.fillRect(x - 2 * px, p.y - 9 * px, w + 4 * px, 12 * px);
          ctx.fillStyle = fill;
          ctx.fillText(text, x, p.y);
        };

        if (lc?.sleep_state === 'asleep') {
          ctx.setLineDash([4 * px, 4 * px]);
          ctx.strokeStyle = 'rgba(161,161,170,0.85)';
          ctx.lineWidth = 3 * px;
          arc(CELL_R + 5); ctx.stroke();
          ctx.setLineDash([]);
          label('zz asleep', 'rgba(212,212,216,0.95)');
          return;
        }
        if (lc?.sleep_state === 'waking') {
          const al = 0.35 + 0.65 * Math.abs(Math.sin(t * 6));
          ctx.strokeStyle = `rgba(245,158,11,${al})`;
          ctx.lineWidth = 3.5 * px;
          arc(CELL_R + 5); ctx.stroke();
          label('waking', `rgba(245,158,11,${0.6 + 0.4 * al})`);
          return;
        }
        // Awake: ripples run outward along the arc. Load sets how fast and how
        // far — an idle cell breathes slowly, a saturated one pulses hard.
        const load = Math.max(0, Math.min(1, (lc?.prb ?? 0) / 100));
        const speed = 0.35 + 1.4 * load;          // ripples per second
        const reach = 18 + 50 * load;             // world px beyond the icon
        ctx.strokeStyle = hexA(color, 0.7);
        ctx.lineWidth = 2.5 * px;
        arc(CELL_R + 3); ctx.stroke();
        for (let k = 0; k < 2; k++) {
          const ph = ((t * speed) + k / 2) % 1;
          ctx.strokeStyle = hexA(color, (1 - ph) * (0.25 + 0.5 * load));
          ctx.lineWidth = (1.5 + 2 * load) * px;
          arc(CELL_R + 3 + ph * reach); ctx.stroke();
        }
        if (lc) label(`${lc.ues} UE · ${Math.round(load * 100)}%`, hexA(color, 1));
      });

      // 2. serving links, data flowing cell → UE
      const positions = new Map<number, { x: number; y: number }>();
      for (const [imsi, tr] of tracks.current) {
        const p = posAt(tr, now);
        positions.set(imsi, p);
        const i = engineCellToIndex(tr.cell, bss.length);
        if (i < 0) continue;
        const c = cellPx[i];
        const dx = p.x - c.x, dy = p.y - c.y;
        const d = Math.hypot(dx, dy);
        if (d < CELL_R + 2) continue;
        const sx = c.x + (dx / d) * CELL_R, sy = c.y + (dy / d) * CELL_R;
        const color = cellColor(i);
        ctx.strokeStyle = hexA(color, 0.22);
        ctx.lineWidth = 1 * px;
        ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(p.x, p.y); ctx.stroke();
        // Throughput → flow speed, on a log scale (kbps spans 4 decades).
        const rate = 10 + 25 * Math.log10(1 + tr.thp / 100);   // screen px / s
        ctx.setLineDash([3 * px, 9 * px]);
        ctx.lineDashOffset = -(t * rate) * px;
        ctx.strokeStyle = hexA(color, 0.9);
        ctx.lineWidth = 2 * px;
        ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(p.x, p.y); ctx.stroke();
        ctx.setLineDash([]);
      }

      // 3. handover flashes: the old link fades, a burst at the UE
      flashes.current = flashes.current.filter(f => now - f.t0 < HO_MS);
      for (const f of flashes.current) {
        const p = positions.get(f.imsi);
        if (!p) continue;
        const k = (now - f.t0) / HO_MS;
        const oi = engineCellToIndex(f.fromCell, bss.length);
        if (oi >= 0) {
          const c = cellPx[oi];
          ctx.strokeStyle = hexA(cellColor(oi), 0.8 * (1 - k));
          ctx.lineWidth = 2.5 * px;
          ctx.setLineDash([6 * px, 4 * px]);
          ctx.beginPath(); ctx.moveTo(c.x, c.y); ctx.lineTo(p.x, p.y); ctx.stroke();
          ctx.setLineDash([]);
        }
        ctx.strokeStyle = `rgba(255,255,255,${0.9 * (1 - k)})`;
        ctx.lineWidth = 2.5 * px;
        ctx.beginPath(); ctx.arc(p.x, p.y, (6 + 30 * ease(k)) * px, 0, Math.PI * 2); ctx.stroke();
        if (k < 0.7) {
          ctx.fillStyle = `rgba(255,255,255,${1 - k / 0.7})`;
          ctx.font = `bold ${10 * px}px ui-monospace, monospace`;
          ctx.fillText('HO', p.x + 8 * px, p.y - 8 * px);
        }
      }

      // 4. UEs on top, in their serving cell's colour
      for (const [imsi, tr] of tracks.current) {
        const p = positions.get(imsi)!;
        const i = engineCellToIndex(tr.cell, bss.length);
        const color = i >= 0 ? cellColor(i) : '#71717a';
        ctx.fillStyle = color;
        ctx.strokeStyle = '#09090b';
        ctx.lineWidth = 1.5 * px;
        ctx.beginPath(); ctx.arc(p.x, p.y, 5 * px, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
        if (zoom > 0.9) {
          ctx.fillStyle = 'rgba(228,228,231,0.75)';
          ctx.font = `${8 * px}px ui-monospace, monospace`;
          ctx.fillText(String(imsi), p.x + 7 * px, p.y + 3 * px);
        }
      }
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [live]);

  if (!live) return null;
  const cellsAsleep = (frame?.cells ?? []).filter(c => c.sleep_state === 'asleep').length;

  return (
    <>
      <canvas
        ref={canvasRef}
        style={{ position: 'absolute', top: 0, left: 0, zIndex: 4, pointerEvents: 'none' }}
      />
      <Panel position="bottom-right" className="mb-4 mr-2 pointer-events-none">
        <div className="flex flex-col gap-1 bg-zinc-950/90 border border-zinc-800 rounded-lg px-3 py-2 backdrop-blur-sm text-[10px] text-zinc-400">
          <div className="flex items-center gap-1.5 font-bold text-zinc-200">
            <span className="w-2 h-2 rounded-full bg-red-500 animate-pulse" /> LIVE
            <span className="font-mono font-normal text-zinc-500">
              tick {frame?.tick ?? 0}{frame?.sim_t != null ? ` · ${frame.sim_t.toFixed(2)} s sim` : ''}
            </span>
          </div>
          <div className="font-mono">
            {frame?.ues?.length ?? 0} UE · {handovers} handover{handovers === 1 ? '' : 's'}
            {cellsAsleep ? ` · ${cellsAsleep} asleep` : ''}
          </div>
          <div className="text-[9px] text-zinc-500 leading-snug max-w-[200px]">
            ripples = cell load · flowing dashes = data to the UE, faster = more throughput · white burst = handover
          </div>
        </div>
      </Panel>
    </>
  );
}
