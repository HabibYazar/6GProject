"""
Scenario translation: platform config -> ns-O-RAN engine parameters.

`nsoran_params` and its helpers decide where the cells, UEs and buildings stand
in the engine's scenario area and turn every config knob into an engine knob.
They used to live in main.py; they are here so code outside the web app can use
them without importing FastAPI, the database and the rest of main — the RL
training kit (`GET /ric/training-kit`) ships this file. main.py re-exports every
name, so `main.nsoran_params` and friends keep working.

Depends only on: math, ns3_bridge, schema, engine_envelope.
"""
from __future__ import annotations

import math

import ns3_bridge
from schema import (NSGSimulationConfig, WallMaterial, BuildingType,
                    PropagationScenario, QOS_5QI_CATALOGUE)
from engine_envelope import (clamp_gnb, clamp_ue, clamp_bw_mhz, clamp_freq_mhz,
                             ue_alloc, UE_PER_CELL_MAX, config_bw_mhz,
                             config_numerology, GNB_MIN, GNB_MAX, UE_MIN,
                             UE_MAX, UE_PER_CELL_MIN,
                             BW_MHZ_MIN, BW_MHZ_MAX, MIN_CELL_SEPARATION_M,
                             max_ue_per_cell_for_bw)


def _layout_spread(points: list) -> float | None:
    """Max distance of any point from the centroid — a rough scale of the layout."""
    pts = [p for p in points if p is not None and math.isfinite(p[0]) and math.isfinite(p[1])]
    if len(pts) < 2:
        return None
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    return max(((p[0] - cx) ** 2 + (p[1] - cy) ** 2) ** 0.5 for p in pts)


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


# The ns-O-RAN scenario is a FIXED 4000x4000 area with the hub at its centre.
_SCEN_CENTER = 2000.0
_SCEN_MIN, _SCEN_MAX = 100.0, 3900.0


def _scene_centroid(points: list) -> tuple:
    """Centroid of ALL config points (cells + UE spawns). This is the ONE reference
    the whole scene is translated by. Using a per-group centroid instead would map
    the cells' centroid AND the UEs' centroid both onto the scenario centre, which
    destroys their relative geometry — UEs clustered off to one side would land in
    the middle of the ring."""
    pts = [p for p in points if p is not None and math.isfinite(p[0]) and math.isfinite(p[1])]
    if not pts:
        return (0.0, 0.0)
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


def _apply_offset(points: list, cx: float, cy: float) -> list:
    """Translate config (x,y) by the shared scene centroid into the engine's fixed
    area, preserving relative geometry; clamp to the area bounds."""
    out = []
    for p in points:
        if p is None or not (math.isfinite(p[0]) and math.isfinite(p[1])):
            continue
        out.append((_clamp(_SCEN_CENTER + (p[0] - cx), _SCEN_MIN, _SCEN_MAX),
                    _clamp(_SCEN_CENTER + (p[1] - cy), _SCEN_MIN, _SCEN_MAX)))
    return out


def _to_scenario(points: list) -> list:
    """Translate points about their own centroid (kept for callers that translate a
    single set). Multi-set callers must share one centroid — see _scene_centroid."""
    return _apply_offset(points, *_scene_centroid(points))


# The engine pins its LTE anchor at the scenario centre. A mmWave cell landing on
# top of it kills the run — no DU metrics at all, or ns-3 aborts outright (both
# verified on the engine; a cell 141 m clear runs fine, 25 m does not). And since
# the scene is translated by its centroid, ANY design with a cell at its centre of
# mass — 4 corners + a middle cell, a symmetric ring — lands exactly there.
_MIN_BS_HUB_M = 150.0
# Rigid translations to try, in order. (0,0) first: never move a scene that is
# already clear. Magnitudes stay well inside the 4000 m area so nothing clamps.
_HUB_SHIFTS = [(0.0, 0.0)] + [
    (r * math.cos(a), r * math.sin(a))
    for r in (200.0, 350.0)
    for a in (math.pi * k / 4 for k in range(8))
]


def _clear_hub_centroid(gnb_pts: list, cx: float, cy: float) -> tuple:
    """Nudge the shared scene centroid so no cell sits on the engine's LTE anchor.

    Shifting the centroid translates the WHOLE scene — cells, UEs and buildings
    alike — so relative geometry is preserved exactly; only the scene's placement
    inside the engine's fixed area changes, which nothing measures.
    """
    for dx, dy in _HUB_SHIFTS:
        c = (cx + dx, cy + dy)
        if all(math.hypot(x - _SCEN_CENTER, y - _SCEN_CENTER) >= _MIN_BS_HUB_M
               for (x, y) in _apply_offset(gnb_pts, *c)):
            return c
    return (cx, cy)   # dense design with no clear placement: run it as designed


# Per-UE DL traffic rate envelope (Mbps). ns-3 mmWave is heavy: a UE group asking
# for 1 Gbps each would bury the sim, and a 0-rate UE tells the RAN nothing.
_UE_RATE_MIN, _UE_RATE_MAX = 0.5, 50.0


# Slot allocation moved to engine_envelope.ue_alloc (shared with nsoran_live).
_ue_alloc = ue_alloc


# Call-model bounds (s). The lower bound used to be 0.5 s "because shorter than
# that is below the engine's reporting resolution". That was wrong in a way
# nothing caught until a constant call model measured EXACTLY ZERO on every
# metric — PRB, PDCP PDUs, throughput.
#
# The measured KPM window is only about 0.35 s of simulated time (a baseline run
# carries ~340 x 1400 B per UE at ~11 Mbps). OnOffApplication always begins with
# an OFF period, so a 0.5 s floor meant the first burst could not fit in the
# window at all; with an exponential model some UEs drew short enough off times
# to squeak in, and with a deterministic one none did. Same offered load, and
# the answer came back 0 vs 16.5 vs 63.9 Mbps depending only on how lucky the
# draws were.
#
# 0.05 s puts several complete on/off cycles inside the window, which is what
# makes the SHAPE of the call process measurable rather than its luck.
_CALL_MIN_S, _CALL_MAX_S = 0.05, 600.0
# What the on+off period is compressed to. Must stay well inside the window
# above for the same reason.
_CALL_PERIOD_S = 0.15


# A UE carries at most this many parallel service streams in the engine.
_MAX_SVCS_PER_UE = 3

# Engine-sane walk speeds (m/s). NOTE the honest limit, measured: MOTION-DRIVEN
# handover churn is NOT observable in a batch run — the sim advances only
# ~0.4-1.5 simulated seconds, and the random walk DIFFUSES (direction changes
# every leg) rather than traverses, so even a x40 speed compression produced
# zero handovers; the compression was therefore removed rather than kept as a
# useless magic constant. What IS real: the configured speed drives the actual
# motion (position-trace step lengths scale with it), which the engine test
# asserts. Handover-margin effects belong to longer/live horizons.
_UE_SPEED_MIN, _UE_SPEED_MAX = 0.5, 40.0


def _ue_speed_specs(ues: list, n_ue: int) -> str:
    """MRO: per-UE walk speeds (m/s), aligned slot-for-slot with ue_positions —
    each UE inherits its group's mobility.speed_mps. The engine used to hardcode
    2-4 m/s, which made the config's speed a silent fake lever."""
    out = []
    for g, k in zip(ues, _ue_alloc(ues, n_ue)):
        try:
            v = float(g.mobility.speed_mps)
        except (AttributeError, TypeError, ValueError):
            v = 1.4
        if not math.isfinite(v) or v <= 0:
            v = 1.4
        out.extend([f"{_clamp(v, _UE_SPEED_MIN, _UE_SPEED_MAX):.1f}"] * k)
    return ";".join(out[:n_ue])


# A waypoint path is expanded (repeat / pingpong) until it covers the run, but
# never past this many points — a long run at a short path would otherwise emit
# thousands of waypoints the sim will never reach.
_MAX_WP_PER_UE = 200
_UE_Z_MIN, _UE_Z_MAX = 1.5, 300.0


def _ue_waypoint_specs(ues: list, n_ue: int, cx: float, cy: float,
                       ue_scen: list, duration_s: float) -> str:
    """Phase 2b: per-UE WAYPOINT paths, aligned slot-for-slot with ue_positions.

    Format per UE slot: '|'-separated 'x,y,z,t' (t = arrival time in seconds,
    t=0 at the UE's own start position); an empty slot leaves that UE on the
    engine's random walk. Empty overall => byte-identical to a pre-2b run.

    `mobility.waypoints` was in the schema and the UI from the start but never
    reached ns-3 — a completely silent lever. It matters more than the speed
    lever it sits next to: the engine's RandomWalk2dOutdoor DIFFUSES (a new
    direction every leg) and nets a few tens of metres against ~350 m cell
    spacing, so no speed makes it cross a boundary, while a waypoint path
    TRAVERSES and does.

    Every UE in a group flies the SAME path translated to its own start
    position, so a group stays spread out. Sharing one absolute path would pile
    the whole group onto a single point, which makes the engine report zero DU
    metrics or abort (see engines/nsoran notes on UE placement).
    """
    out: list[str] = []
    slot = 0
    for g, k in zip(ues, _ue_alloc(ues, n_ue)):
        mob = getattr(g, "mobility", None)
        wps = list(getattr(mob, "waypoints", None) or [])
        # (x, y, z, speed-to-reach) in SCENARIO coordinates, invalid points dropped
        legs: list[tuple] = []
        for w in wps:
            p = getattr(w, "position", None)
            try:
                x, y, z = float(p.x), float(p.y), float(getattr(p, "z", 0.0) or 0.0)
                v = float(getattr(w, "speed_mps", 5.0) or 5.0)
            except (AttributeError, TypeError, ValueError):
                continue
            if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z) and math.isfinite(v)):
                continue
            legs.append((_SCEN_CENTER + (x - cx), _SCEN_CENTER + (y - cy),
                         _clamp(z, _UE_Z_MIN, _UE_Z_MAX),
                         _clamp(v, _UE_SPEED_MIN, _UE_SPEED_MAX)))
        if len(legs) < 2:
            # One point (or none) is a path the UE never moves along once it is
            # anchored to its own start — keep the random walk instead.
            out.extend([""] * k)
            slot += k
            continue

        mode = str(getattr(mob, "waypoint_mode", "pingpong") or "pingpong")
        # One full lap to append each time the path runs out, expanded until it
        # outlasts the run. 'repeat' closes the loop back to the start (a
        # WaypointMobilityModel interpolates between waypoints, so it flies home
        # rather than teleporting); 'pingpong' retraces the path in reverse. A
        # reverse leg is flown at the speed of the waypoint it starts from.
        cycle = list(legs) if mode == "repeat" else list(reversed(legs[:-1])) + legs[1:]
        path = list(legs)
        if mode != "once":
            while len(path) < _MAX_WP_PER_UE:
                path.extend(cycle)
                # One cycle of wall time is enough to cover the run.
                if _path_seconds(path) >= float(duration_s or 0):
                    break
        path = path[:_MAX_WP_PER_UE]

        for _ in range(k):
            if slot >= len(ue_scen):
                break
            # Anchor the path at THIS UE's start position (already past the
            # building / base-station / pile-up guards), so the group keeps its
            # spread and no UE teleports at t=0.
            ox, oy = ue_scen[slot][0] - path[0][0], ue_scen[slot][1] - path[0][1]
            pts, t, px, py, pz = [], 0.0, path[0][0] + ox, path[0][1] + oy, path[0][2]
            pts.append(f"{px:.1f},{py:.1f},{pz:.1f},0.000")
            for (x, y, z, v) in path[1:]:
                nx = _clamp(x + ox, _SCEN_MIN, _SCEN_MAX)
                ny = _clamp(y + oy, _SCEN_MIN, _SCEN_MAX)
                d = math.dist((px, py, pz), (nx, ny, z))
                if d < 0.5:      # same point after clamping — nothing to fly
                    continue
                t += d / max(v, _UE_SPEED_MIN)
                pts.append(f"{nx:.1f},{ny:.1f},{z:.1f},{t:.3f}")
                px, py, pz = nx, ny, z
            out.append("|".join(pts) if len(pts) > 1 else "")
            slot += 1

    out = out[:n_ue]
    out.extend([""] * (n_ue - len(out)))
    return ";".join(out) if any(out) else ""


def _path_seconds(path: list) -> float:
    """Wall time a waypoint path takes at its per-leg speeds (scenario frame)."""
    t = 0.0
    for i in range(1, len(path)):
        x0, y0, z0, _ = path[i - 1]
        x1, y1, z1, v = path[i]
        t += math.dist((x0, y0, z0), (x1, y1, z1)) / max(v, _UE_SPEED_MIN)
    return t


# Link-level error models the fork ships. The default is an LTE
# mutual-information model on a 5G engine; the rest are 3GPP NR EESM —
# CC = Chase Combining (retransmit the same bits), IR = Incremental Redundancy
# (new parity, which is what NR does), T1/T2 = MCS table 1 (64QAM) / 2 (256QAM).
_ERROR_MODEL = {
    "lte_mi": "ns3::MmWaveLteMiErrorModel",
    "nr_cc_table1": "ns3::MmWaveEesmCcT1",
    "nr_cc_table2": "ns3::MmWaveEesmCcT2",
    "nr_ir_table1": "ns3::MmWaveEesmIrT1",
    "nr_ir_table2": "ns3::MmWaveEesmIrT2",
}


# Beamforming models the fork actually ships. SVD is the engine default and an
# optimistic upper bound (best beam from perfect channel knowledge); codebook is
# what real hardware is restricted to.
_BEAMFORMING = {
    "svd": "ns3::MmWaveSvdBeamforming",
    "dft": "ns3::MmWaveDftBeamforming",
    "codebook": "ns3::MmWaveCodebookBeamforming",
}


def _gnb_antenna_specs(bss: list) -> str:
    """Phase 2c: per-gNB antenna panel, ';'-sep 'azimuth_deg,tilt_deg,rows,cols'
    aligned with gnb_positions. Azimuth stays in the CONFIG's compass convention
    (0 = North, clockwise) — the scenario converts it to ns-3's phi.

    `antenna.azimuth_deg` / `tilt_deg` were in the schema and the UI from the
    start and never reached ns-3. They were written off as "N/A by engine
    paradigm — the beam is steered at the UE", which is only half the story: the
    array's GCS->LCS rotation is applied, but the PhasedArrayModel element
    defaults to isotropic, and rotating isotropic elements cancels out exactly.
    Orientation therefore only bites with settings.antenna_element = '3gpp'.

    Emits a spec whenever any cell asks for a non-default panel, so an untouched
    config still runs on the engine's global 8x8 default.
    """
    specs, any_set = [], False
    for b in bss:
        a = getattr(b.radio, "antenna", None)
        az = float(getattr(a, "azimuth_deg", 0.0) or 0.0) if a else 0.0
        tilt = float(getattr(a, "tilt_deg", 0.0) or 0.0) if a else 0.0
        mm = getattr(a, "massive_mimo", None) if a else None
        rows = int(getattr(mm, "rows", 8) or 8) if mm else 8
        cols = int(getattr(mm, "cols", 8) or 8) if mm else 8
        az = az % 360.0 if math.isfinite(az) else 0.0
        tilt = _clamp(tilt, -90.0, 90.0) if math.isfinite(tilt) else 0.0
        rows, cols = int(_clamp(rows, 1, 16)), int(_clamp(cols, 1, 16))
        pol = float(getattr(mm, "polarization_deg", 0.0) or 0.0) if mm else 0.0
        pol = _clamp(pol, -90.0, 90.0) if math.isfinite(pol) else 0.0
        hs = float(getattr(mm, "h_spacing_wl", 0.5) or 0.5) if mm else 0.5
        vs = float(getattr(mm, "v_spacing_wl", 0.5) or 0.5) if mm else 0.5
        hs = _clamp(hs, 0.1, 4.0) if math.isfinite(hs) else 0.5
        vs = _clamp(vs, 0.1, 4.0) if math.isfinite(vs) else 0.5
        # Element beamwidth + boresight gain, read only by the elements that
        # have them (cosine, parabolic, circular). Sent unconditionally because
        # the element is a network-wide setting and the panel spec is per cell:
        # deciding here which fields "apply" would duplicate that logic in two
        # places and let them drift.
        hbw = float(getattr(a, "horizontal_beamwidth_deg", 65.0) or 65.0) if a else 65.0
        vbw = float(getattr(a, "vertical_beamwidth_deg", 65.0) or 65.0) if a else 65.0
        gain = float(getattr(a, "gain_dbi", 8.0) or 8.0) if a else 8.0
        hbw = _clamp(hbw, 1.0, 360.0) if math.isfinite(hbw) else 65.0
        vbw = _clamp(vbw, 1.0, 360.0) if math.isfinite(vbw) else 65.0
        gain = _clamp(gain, -30.0, 60.0) if math.isfinite(gain) else 8.0
        specs.append(f"{az:.1f},{tilt:.1f},{rows},{cols},{pol:.1f},{hs:.2f},"
                     f"{vs:.2f},{hbw:.1f},{vbw:.1f},{gain:.1f}")
        any_set = (any_set or az != 0.0 or tilt != 0.0 or rows != 8 or cols != 8
                   or pol != 0.0 or hs != 0.5 or vs != 0.5
                   or hbw != 65.0 or vbw != 65.0 or gain != 8.0)
    return ";".join(specs) if any_set else ""


def _gnb_band_specs(bss: list) -> str:
    """Per-gNB carrier, ';'-sep 'freq_mhz,bw_mhz,numerology', gnb_positions-aligned.

    **THE SLOW TIER CANNOT READ THIS AND THAT IS THE POINT.** `scenario-zero`
    builds one `MmWaveHelper` with one `--frequency` and one `--bandwidth`, so
    ns-3 runs a single carrier for the whole scene and `nsoran_params` has
    always taken `bss[0].radio.band` for everybody. A config where the cells
    carry different bands was therefore silently flattened to the first one.

    Tier B has no such constraint — it computes a window per cell in closed
    form, so a per-cell carrier costs it nothing — and every reference
    scenario this project compares against is multi-band: VIAVI's captured
    runs are three sites x three sectors on N77 (3600 MHz, 40 MHz) and N28
    (728 MHz, 10 MHz), which is sixteen of the twenty on disk.

    So this is emitted for the tier that can use it and ignored by the tier
    that cannot — `_PARAM_ENV` has no entry for it, so nothing reaches ns-3
    and no slow-tier run changes. Emitted only when the cells actually
    DIFFER, so a single-band config produces the same payload it always has.
    """
    specs, differs = [], False
    first = None
    for b in bss:
        band = getattr(b.radio, "band", None)
        f = clamp_freq_mhz(getattr(band, "frequency_mhz", 3500.0) or 3500.0) if band else 3500.0
        w = clamp_bw_mhz(getattr(band, "bandwidth_mhz", 20.0) or 20.0) if band else 20.0
        mu = int(_clamp(getattr(band, "numerology", 2) if band else 2, 0, 6))
        specs.append(f"{f:.1f},{w:.1f},{mu}")
        first = first if first is not None else specs[0]
        differs = differs or specs[-1] != first
    return ";".join(specs) if differs else ""


def _ue_heights(ues: list, n_ue: int) -> list:
    """Per-UE antenna height (m), aligned slot-for-slot with ue_positions. The
    engine hardcoded 3 m for every node, so this was inert."""
    out = []
    for g, k in zip(ues, _ue_alloc(ues, n_ue)):
        try:
            h = float(getattr(g, "height_m", 1.5) or 1.5)
        except (TypeError, ValueError):
            h = 1.5
        if not math.isfinite(h):
            h = 1.5
        out.extend([_clamp(h, 0.5, 150.0)] * k)
    out = out[:n_ue]
    out.extend([1.5] * (n_ue - len(out)))
    return out


_CALL_DIST = {"exponential": 0, "constant": 1, "uniform": 2, "pareto": 3}


def _enum_str(v, default: str) -> str:
    """The wire value of a str-Enum field, whether it arrived as the enum or as
    a plain string.

    str() on a `class X(str, Enum)` member gives 'X.MEMBER', not its value —
    which silently turns every enum lookup into the default. Measured: a
    service asking for pareto bursts and TCP reached the engine as exponential
    UDP, and nothing anywhere reported a problem.
    """
    if v is None:
        return default
    return str(getattr(v, "value", v)) or default


def _qci_or_default(qci) -> int:
    """Keep only 5QIs the engine's QoS table can answer for.

    An unknown 5QI is not a validation nicety: EpsBearer's priority / delay
    budget / error-rate lookup ends in NS_FATAL_ERROR, so it would abort the
    run at the first bearer setup. The engine falls back to 9 as well — doing
    it here too means the spec string and the run agree on what was requested.
    """
    try:
        q = int(qci)
    except (TypeError, ValueError):
        return 9
    return q if q in QOS_5QI_CATALOGUE else 9


def _slice_policy_spec(config) -> str:
    """'qci:max[:min[:dedicated]]' in percent, ';'-separated — the initial
    slice partitioning the scheduler starts from.

    Until now this string only ever came from the live E2 control path, so a
    saved scenario could not carry a slice policy at all. Slices with every
    ratio at zero are dropped rather than sent as '0:0:0': an all-zero entry
    reads as "capped at nothing" and would starve the slice completely.
    """
    parts = []
    for p in (getattr(config, "slices", None) or []):
        mx = _clamp(float(p.max_pct or 0.0), 0.0, 100.0)
        mn = _clamp(float(p.min_pct or 0.0), 0.0, 100.0)
        dd = _clamp(float(p.dedicated_pct or 0.0), 0.0, 100.0)
        if mx <= 0.0 and mn <= 0.0 and dd <= 0.0:
            continue
        parts.append(f"{_qci_or_default(p.qos_id)}:{mx:.1f}:{mn:.1f}:{dd:.1f}")
    return ";".join(parts)


def _fault_spec(config, bss: list) -> str:
    """'cell,start_s,duration_s,type,value' per fault, ';'-separated.

    The config names the failing cell by id; the engine indexes cells by
    position order, so the id is resolved here. A fault on a cell that is not
    in the run is DROPPED rather than remapped to index 0 — silently breaking
    a different cell than the one asked for is worse than breaking none.
    """
    index = {b.id: i for i, b in enumerate(bss)}
    parts = []
    for a in (getattr(config, "anomalies", None) or []):
        kind = _enum_str(a.type, "radio_degradation")
        # A handover block is the anchor RRC's, not a cell's — one LTE anchor
        # admits handovers for every cell here — so it is emitted without the
        # cell lookup that would otherwise drop it when the id is stale.
        if kind == "handover_block":
            parts.append(f"0,{float(a.start_s):.3f},{float(a.duration_s):.3f},3,0")
            continue
        i = index.get(a.cell_id)
        if i is None:
            continue
        if kind == "cell_outage":
            parts.append(f"{i},{float(a.start_s):.3f},{float(a.duration_s):.3f},1,0")
            continue
        if kind == "noise_rise":
            rise = _clamp(float(getattr(a, "noise_rise_db", None) or 20.0), 1.0, 60.0)
            parts.append(
                f"{i},{float(a.start_s):.3f},{float(a.duration_s):.3f},2,{rise:.1f}")
            continue
        if a.tx_power_dbm is not None:
            to_dbm = _clamp(float(a.tx_power_dbm), 0.0, 50.0)
        else:
            # -3 dB: half the radiated power, the mildest degradation anyone
            # would call a fault.
            base = float(getattr(bss[i].radio, "tx_power_dbm", 44.0) or 44.0)
            to_dbm = _clamp(base - 3.0, 0.0, 50.0)
        parts.append(f"{i},{float(a.start_s):.3f},{float(a.duration_s):.3f},0,{to_dbm:.1f}")
    return ";".join(parts)


def _ue_slice_specs(ues: list, n_ue: int) -> str:
    """Level-5: per-UE service list, aligned slot-for-slot with ue_positions.

    Format per UE slot: 'qci,rate_mbps[,on_s,off_s]' per service, services
    joined by '|'. Until now a group's services were COLLAPSED into one stream
    (rates summed, first 5QI, first call model) — so "a car carrying voice +
    data" was unrepresentable. Each service is now its own traffic stream with
    its own rate and its own call model, so the per-UE traffic MIX is real.

    Honest limits: all of a UE's streams ride ONE bearer whose QCI is the FIRST
    service's (a second dedicated bearer reaches the MAC but segfaults the sim —
    see engines/nsoran notes), and the MAC scheduler treats a UE's LCs as a
    single flow anyway, so slicing granularity stays per-UE.

    The optional on/off pair is the call model, TIME COMPRESSED to a
    _CALL_PERIOD_S period with the on:off ratio preserved — OnOffApplication
    starts silent and the measured window is only ~0.35 s of simulated time, so
    literal human-scale call times measure zero. The ratio is the part of a call
    model that survives a horizon this short; the absolute durations are not.
    Two more trailing fields carry the distribution family and the transport.
    Old single-service spec strings stay valid.
    """
    out = []
    for g, k in zip(ues, _ue_alloc(ues, n_ue)):
        svcs = list(g.services or [])[:_MAX_SVCS_PER_UE]
        parts = []
        # Clamp each rate, then scale the set down if the UE's total exceeds the
        # engine envelope — proportions between services are preserved.
        rates = []
        for s in svcs:
            r = max(0.0, float(s.target_throughput_gbps)) * 1000.0
            rates.append(r if math.isfinite(r) and r > 0 else 0.0)
        total = sum(rates)
        scale = _UE_RATE_MAX / total if total > _UE_RATE_MAX else 1.0
        for s, r in zip(svcs, rates):
            if r <= 0:
                continue
            rate = _clamp(r * scale, _UE_RATE_MIN, _UE_RATE_MAX)
            spec = f"{int(_qci_or_default(s.qos_id))},{rate:.2f}"
            dist = _CALL_DIST.get(_enum_str(
                getattr(s, "call_distribution", None), "exponential"), 0)
            proto = 1 if _enum_str(getattr(s, "protocol", None), "udp") == "tcp" else 0
            if s.avg_call_duration_s and s.avg_call_duration_s > 0:
                on_s = _clamp(float(s.avg_call_duration_s), _CALL_MIN_S, _CALL_MAX_S)
                off_s = _clamp(float(s.avg_idle_duration_s or 0.0), 0.0, _CALL_MAX_S)
                period = on_s + off_s
                if period > _CALL_PERIOD_S:
                    # Compress to the window, keeping the on:off RATIO — which
                    # is the part of a call model that survives a horizon this
                    # short. Absolute human-scale durations cannot.
                    squeeze = _CALL_PERIOD_S / period
                    on_s, off_s = on_s * squeeze, off_s * squeeze
                spec += f",{on_s:.3f},{off_s:.3f},{dist},{proto}"
            elif proto:
                # No call model but TCP: the trailing fields are positional, so
                # the on/off pair has to be there for proto to be read at all.
                # 0/0 is the scenario's own "continuous" marker.
                spec += f",0,0,{dist},{proto}"
            parts.append(spec)
        out.extend(["|".join(parts) if parts else "9,3.00"] * k)
    return ";".join(out[:n_ue])


def _ue_spread_m(isd_cell: float) -> float:
    """How far a group's UEs fan out around its spawn point.

    This used to be a flat 60 m, which quietly broke the engine: a config with one
    UE group — the normal case — put every UE inside one cell's skirt and left the
    other cells with no traffic at all. ns-O-RAN does not survive that (verified:
    the same 5-cell scenario yields zero DU metrics with a 60 m ring and full
    throughput/SINR/PRB once the UEs are spread), and it violates the engine's own
    envelope rule that every cell must carry load. Scaling with the cell spacing
    also matches the schema, which calls the spawn a CENTRE that UEs distribute
    from — the 60 m was never the user's intent.
    """
    return _clamp(0.6 * isd_cell, 80.0, 500.0)


# A group that WALKS A PATH is a formation, not a population. Keep it loose
# enough that no two UEs are co-located and tight enough that the path still
# means something.
_UE_FORMATION_M = 15.0


def _group_spread_m(group, population_m: float) -> float:
    """How far THIS group fans out. A group with an explicit waypoint path gets a
    tight formation; a group with only a spawn point gets the population disc.

    The distinction matters because the two say different things. A bare spawn
    point is, per the schema, a CENTRE that UEs distribute from — spreading it
    wide is what the user meant, and it is what keeps every cell loaded. A
    WAYPOINT PATH is the opposite: an explicit statement of where these UEs are
    and where they go, and the population disc destroys it. Measured 2026-09-09
    on a handover design whose four pedestrians were meant to walk a 40 m line:
    the disc radius came out at 80 m, so they were scattered over 160 m — one
    parked on Site-A, two by Site-B, one at Site-C — each shuffling 4 m east.
    Nothing errored; the run reported zero handovers and read as a broken
    feature, when what actually shipped was four static UEs and no crossing.
    """
    mob = getattr(group, "mobility", None)
    if len(list(getattr(mob, "waypoints", None) or [])) >= 2:
        return _UE_FORMATION_M
    return population_m


def _ue_scenario_positions(ues: list, n_ue: int, cx: float, cy: float,
                           spread_m: float) -> list:
    """Expand UE groups into exactly n_ue per-UE scenario positions: split the
    n_ue slots across groups by count share, distribute each group's UEs over a
    disc around its spawn point, translated by the SHARED scene centroid (cx, cy)
    so the UEs keep their real position relative to the cells.

    `spread_m` is the POPULATION radius; a group that walks a waypoint path
    overrides it with a formation — see _group_spread_m."""
    if not ues:
        return []
    centres = _apply_offset([(g.spawn_position.x, g.spawn_position.y) for g in ues], cx, cy)
    alloc = _ue_alloc(ues, n_ue)
    out = []
    for grp, (gx, gy), k in zip(ues, centres, alloc):
        # Per group, never rebinding spread_m — one walking group must not turn
        # every later group into a formation too.
        radius = _group_spread_m(grp, spread_m)
        # Sunflower (golden-angle) placement: fills the disc evenly, so the
        # UEs cover an area like a real population instead of sitting on one
        # ring at a single radius.
        pts = []
        for j in range(k):
            r = radius * math.sqrt((j + 0.5) / max(1, k))
            ang = j * 2.399963229728653
            pts.append((r * math.cos(ang), r * math.sin(ang)))
        if not pts:
            continue
        # ...then re-centre it on the spawn point. The golden-angle spiral has no
        # point at the origin and its own centroid drifts off-centre at small k —
        # badly. A group of ONE (the single walking UE of a handover test) landed
        # a full spread_m * sqrt(0.5) away: measured 127 m east of where it was
        # placed, which moved it from 80 m off the serving cell to 207 m and
        # pushed the far end of its waypoint path 47 m PAST the target cell
        # instead of 80 m short of it. The docstring's promise — "the UEs keep
        # their real position relative to the cells" — only holds once the
        # group's centroid is the spawn point, so make it so for every k.
        mx = sum(q[0] for q in pts) / len(pts)
        my = sum(q[1] for q in pts) / len(pts)
        for (dx, dy) in pts:
            out.append((_clamp(gx + dx - mx, _SCEN_MIN, _SCEN_MAX),
                        _clamp(gy + dy - my, _SCEN_MIN, _SCEN_MAX)))
    return out[:n_ue]


# 3GPP TR 38.901 pathloss is only defined for d2D >= 10 m, and at d2D = 0 it is a
# log10(0): a UE dropped exactly on a cell NaNs that link and silently kills the
# run's whole DU reporting (no DRB.UEThpDl / PRB at all — verified on the engine).
# A map drag can put a UE spawn straight onto a cell, so keep every UE clear of
# every base station — including the LTE hub the engine pins at the scene centre.
_MIN_UE_BS_M = 10.0


def _separate_ues(ue_pts: list, bs_pts: list) -> list:
    """Push any UE that landed on top of a base station out to _MIN_UE_BS_M,
    radially (so it keeps its bearing). A 10 m nudge is invisible at scenario
    scale and never reorders which cell is nearest."""
    out = []
    for (x, y) in ue_pts:
        for (bx, by) in bs_pts:
            dx, dy = x - bx, y - by
            d = math.hypot(dx, dy)
            if d < _MIN_UE_BS_M:
                if d < 1e-9:
                    dx, dy, d = 1.0, 0.0, 1.0   # exactly co-located: any bearing
                x, y = bx + dx / d * _MIN_UE_BS_M, by + dy / d * _MIN_UE_BS_M
        out.append((_clamp(x, _SCEN_MIN, _SCEN_MAX), _clamp(y, _SCEN_MIN, _SCEN_MAX)))
    return out


def _rebalance_ue_cells(ue_pts: list, gnb_pts: list) -> list:
    """Keep any one cell from serving too many UEs — the mmWave heap-abort guard.

    ns-O-RAN's mmWave stack corrupts its heap (malloc(): invalid size -> abort,
    no KPM) when ~a dozen UEs land on ONE cell, which a 'stadium crowd on a
    single spawn point' produces. Two things make a light touch insufficient:
    the engine attaches by RSRP (not geometry), so a cell in the MIDDLE of a
    cluster draws even the UEs geometrically nearest a neighbour; and the abort
    is PROBABILISTIC (verified on the user's exact geometry: one run put 7 UEs on
    the centre cell and survived, another put 12 and aborted). So relocating just
    the geometric overflow isn't enough — a centre cell still steals its
    neighbours' UEs and drifts back into the abort zone.

    When any cell would be nearest to more than the trigger cap, rebuild the UEs
    as a BALANCED scatter: an even share per cell, each pinned in a 30-75 m ring
    so that cell's RSRP unambiguously owns it. The engine is a fixed hub-and-ring
    LOAD VALIDATOR, not a stadium simulator; a dense venue really is served by
    several sectors sharing the crowd, so this preserves what the run measures
    (per-cell load, UE count, band) while keeping the stack alive. Well-spread
    designs (no cell over the cap) are returned untouched.
    """
    n = len(gnb_pts)
    if n < 2 or not ue_pts:
        return ue_pts
    m = len(ue_pts)
    cap = max(UE_PER_CELL_MAX, math.ceil(m / n))

    def nearest(p):
        return min(range(n), key=lambda c: math.hypot(p[0] - gnb_pts[c][0],
                                                       p[1] - gnb_pts[c][1]))

    counts = [0] * n
    for p in ue_pts:
        counts[nearest(p)] += 1
    if max(counts) <= cap:
        return ue_pts                       # already engine-safe; leave the design

    alloc = [m // n + (1 if i < m % n else 0) for i in range(n)]
    out = []
    for c in range(n):
        cxu, cyu = gnb_pts[c]
        k = alloc[c]
        for j in range(k):
            # golden-angle ring, 30-75 m out; per-cell phase so cells differ.
            r = 30.0 + 45.0 * math.sqrt((j + 0.5) / max(1, k))
            ang = j * 2.399963229728653 + c
            out.append((_clamp(cxu + r * math.cos(ang), _SCEN_MIN, _SCEN_MAX),
                        _clamp(cyu + r * math.sin(ang), _SCEN_MIN, _SCEN_MAX)))
    return out[:m]


def _fmt_positions(pts: list, heights: list | None = None) -> str:
    """';'-sep 'x,y' or 'x,y,z'. The engine's parser hardcoded z=3 for every node
    until 2026-07-26, so base_stations[].position.z and the UE height were both
    inert — a 25 m mast and a 1.5 m handset were the same height to the channel
    model. Two-field records still parse and keep the old 3 m."""
    if heights is None:
        return ";".join(f"{x:.1f},{y:.1f}" for (x, y) in pts)
    return ";".join(f"{x:.1f},{y:.1f},{_clamp(z, 0.5, 150.0):.1f}"
                    for (x, y), z in zip(pts, heights))


# Exterior wall material → the code the scenario maps to ns-3 Building::ExtWallsType.
_WALL_CODE = {WallMaterial.WOOD: 0, WallMaterial.CONCRETE_WITH_WINDOWS: 1, WallMaterial.CONCRETE: 2}
# Building type -> the code the scenario maps to ns-3 Building::Type. Was
# hardcoded Office for every building.
_BLD_TYPE_CODE = {BuildingType.RESIDENTIAL: 0, BuildingType.OFFICE: 1,
                  BuildingType.INDUSTRIAL: 2}
# The 3GPP propagation environment the engine should build. UMa-Buildings is the
# same UMa pathloss — the buildings themselves switch the condition model.
_PROP_SCENARIO = {PropagationScenario.UMA: "uma", PropagationScenario.UMA_BUILDINGS: "uma",
                  PropagationScenario.UMI: "umi", PropagationScenario.RMA: "rma"}
_MAX_BUILDINGS = 30   # keep ns-3 fast; the engine is a validation tier, not a GIS


def _building_rects(buildings: list, cx: float, cy: float) -> list:
    """Level-4: the config's buildings as (x0, x1, y0, y1, z0, z1, wall) in
    scenario coords — translated by the SAME scene offset as the cells/UEs so
    obstacles stay where the user drew them relative to the RAN."""
    # Overlapping boxes (an OSM import's adjacent footprints) NS_FATAL the whole
    # ns-3 run — same guard as the REM path, applied BEFORE the count cap so the
    # 30 kept are all valid.
    buildings, _ = ns3_bridge.deoverlap_buildings(buildings)
    rects = []
    for b in (buildings or [])[:_MAX_BUILDINGS]:
        bb = b.bounds
        vals = (bb.x_min, bb.x_max, bb.y_min, bb.y_max, bb.z_min, bb.z_max)
        if not all(math.isfinite(v) for v in vals):
            continue
        pts = _apply_offset([(bb.x_min, bb.y_min), (bb.x_max, bb.y_max)], cx, cy)
        if len(pts) != 2:
            continue
        (x0, y0), (x1, y1) = pts
        if x1 - x0 < 1.0 or y1 - y0 < 1.0:      # clamped away / degenerate
            continue
        z0 = max(0.0, bb.z_min)
        z1 = max(z0 + 1.0, bb.z_max)
        rects.append((x0, x1, y0, y1, z0, z1, _WALL_CODE.get(b.wall_material, 2),
                      _BLD_TYPE_CODE.get(b.building_type, 1),
                      int(_clamp(getattr(b, "floors", 1) or 1, 1, 30)),
                      int(_clamp(getattr(b, "rooms_x", 1) or 1, 1, 20)),
                      int(_clamp(getattr(b, "rooms_y", 1) or 1, 1, 20))))
    return rects


def _fmt_buildings(rects: list) -> str:
    """The scenario turns these into real ns-3 Buildings and switches the channel
    to BuildingsChannelConditionModel (real LOS/NLOS).

    Fields 8-11 (type, floors, roomsX, roomsY) used to be hardcoded Office/1/1/1
    in the scenario, so four schema fields were inert. ns-3 counts internal
    walls from the room and floor grid, so they are real propagation inputs.
    """
    return ";".join(f"{x0:.1f},{x1:.1f},{y0:.1f},{y1:.1f},{z0:.1f},{z1:.1f},{w},{t},{fl},{rx},{ry}"
                    for (x0, x1, y0, y1, z0, z1, w, t, fl, rx, ry) in rects)


# Clearance when evicting a UE from a building it was drawn inside.
_BLD_MARGIN_M = 2.0


def _push_out_of_buildings(ue_pts: list, rects: list) -> list:
    """Move any UE that starts inside a building out through its nearest wall.

    The engine walks UEs with ns-3's RandomWalk2dOutdoorMobilityModel, which
    asserts every node starts OUTDOORS — a UE inside a building aborts the whole
    run at t=0 (`NS_ASSERT cond="!inside"`), so one badly placed UE takes the
    scenario down. Drawing a building over a UE spawn is an easy thing to do on
    the map, so fix the placement rather than let the engine die.
    """
    if not rects:
        return ue_pts
    out = []
    for (x, y) in ue_pts:
        for _ in range(4):          # evicting from one box can enter another
            inside = next((r for r in rects if r[0] <= x <= r[1] and r[2] <= y <= r[3]),
                          None)
            if inside is None:
                break
            x0, x1, y0, y1 = inside[:4]
            _, (x, y) = min(
                ((x - x0, (x0 - _BLD_MARGIN_M, y)), (x1 - x, (x1 + _BLD_MARGIN_M, y)),
                 (y - y0, (x, y0 - _BLD_MARGIN_M)), (y1 - y, (x, y1 + _BLD_MARGIN_M))),
                key=lambda t: t[0])
        out.append((_clamp(x, _SCEN_MIN, _SCEN_MAX), _clamp(y, _SCEN_MIN, _SCEN_MAX)))
    return out


# A placed UE counts as indoors within this distance of a wall. Positions are
# written to the engine at 0.1 m resolution, so anything closer than a few
# rounding steps could cross into the building on the way out.
_BLD_TOUCH_M = 0.25


def _placement_ok(x: float, y: float, rects: list, bs_pts: list) -> bool:
    """Is (x, y) a position the engine accepts for a UE at t=0: inside the
    scenario area, clear of every building, and not on top of a base station."""
    if not (_SCEN_MIN <= x <= _SCEN_MAX and _SCEN_MIN <= y <= _SCEN_MAX):
        return False
    t = _BLD_TOUCH_M
    if any(r[0] - t <= x <= r[1] + t and r[2] - t <= y <= r[3] + t for r in rects):
        return False
    return all(math.hypot(x - bx, y - by) >= _MIN_UE_BS_M - 1e-6 for (bx, by) in bs_pts)


def _ensure_outdoor(ue_pts: list, rects: list, bs_pts: list) -> list:
    """Final placement guarantee: every UE outdoors and off the base stations.

    `_push_out_of_buildings` and `_separate_ues` each fix one thing and can undo
    the other, and the building push alone can fail: `deoverlap_buildings` keeps
    neighbours only `_BLD_GAP_M` (0.5 m) apart, less than the 2 m eviction margin,
    so a UE pushed out through that gap lands in the next building and its four
    tries ping-pong between the two. Any UE left indoors aborts the engine's
    RandomWalk2dOutdoorMobilityModel at t=0 (`NS_ASSERT cond="!inside"`).

    UEs that already satisfy every rule are returned untouched, so a well-placed
    design produces the same engine input as before. A violating UE moves to the
    nearest valid point: first the exits of the boxes it is in and the radial push
    off a too-close cell, then an outward spiral search.
    """
    out = []
    for (x, y) in ue_pts:
        if _placement_ok(x, y, rects, bs_pts):
            out.append((x, y))
            continue
        m = _BLD_MARGIN_M
        cands = []
        for r in rects:
            if r[0] - m <= x <= r[1] + m and r[2] - m <= y <= r[3] + m:
                cands += [(r[0] - m, y), (r[1] + m, y), (x, r[2] - m), (x, r[3] + m)]
        for (bx, by) in bs_pts:
            d = math.hypot(x - bx, y - by)
            if d < _MIN_UE_BS_M:
                ux, uy = ((x - bx) / d, (y - by) / d) if d > 1e-9 else (1.0, 0.0)
                cands.append((bx + ux * (_MIN_UE_BS_M + 0.5), by + uy * (_MIN_UE_BS_M + 0.5)))
        good = [c for c in cands if _placement_ok(c[0], c[1], rects, bs_pts)]
        if good:
            out.append(min(good, key=lambda c: math.hypot(c[0] - x, c[1] - y)))
            continue
        found = None
        r_step = 2.0
        radius = r_step
        while found is None and radius <= (_SCEN_MAX - _SCEN_MIN) * 1.5:
            n = max(8, int(2 * math.pi * radius / r_step))
            for k in range(n):
                a = 2 * math.pi * k / n
                c = (x + radius * math.cos(a), y + radius * math.sin(a))
                if _placement_ok(c[0], c[1], rects, bs_pts):
                    found = c
                    break
            radius += r_step
        out.append(found if found is not None else (x, y))
    return out


# RU sleep depths as the engine numbers them, with the physical wake-up latency
# each one implies (the flexible BS power model's SM1/SM2/SM3 sleep modes).
_SLEEP_DEPTH = {"none": 0, "micro": 1, "light": 2, "deep": 3}
_SLEEP_WAKE_MS = {"none": 0.0, "micro": 0.071, "light": 1.0, "deep": 10.0}


def _sleep_params(config: NSGSimulationConfig, bss: list) -> dict:
    """Per-cell RU sleep profiles + the network-wide controller thresholds.

    Returns an EMPTY spec unless at least one cell actually asks to sleep, so
    configs that don't use the lever produce byte-identical engine runs.
    """
    specs, any_on = [], False
    for b in bss:
        sp = getattr(b.radio, "sleep", None)
        mode = getattr(sp, "mode", "none") if sp else "none"
        depth = _SLEEP_DEPTH.get(mode, 0)
        idle = float(getattr(sp, "idle_timer_ms", 200.0) or 200.0) if sp else 200.0
        wake = getattr(sp, "wake_delay_ms", None) if sp else None
        if wake is None:
            wake = _SLEEP_WAKE_MS.get(mode, 10.0)
        specs.append(f"{depth},{max(1.0, idle):.1f},{max(0.0, float(wake)):.3f}")
        any_on = any_on or depth > 0
    if not any_on:
        return {"gnb_sleep": ""}
    s = config.settings
    draws = getattr(s, "sleep_power_a", None) or {}
    out = {
        "gnb_sleep": ";".join(specs),
        "sleep_wake_load_pct": round(_clamp(
            float(getattr(s, "sleep_wake_load_pct", 60.0) or 60.0), 0.0, 100.0), 1),
        "sleep_wake_hold_ms": round(_clamp(
            float(getattr(s, "sleep_wake_hold_ms", 500.0) or 0.0), 0.0, 60000.0), 1),
        "sleep_idle_duty_pct": round(_clamp(
            float(getattr(s, "sleep_idle_duty_pct", 0.0) or 0.0), 0.0, 100.0), 1),
    }
    for key, env in (("micro", "sleep_micro_a"), ("light", "sleep_light_a"),
                     ("deep", "sleep_deep_a")):
        if draws.get(key) is not None:
            out[env] = round(_clamp(float(draws[key]), 0.0, 2000.0), 2)
    return out


def _first_not_none(*vals):
    """The first argument that is not None. `a or b` cannot be used on a
    numeric config field: 0.0 and 0 are legitimate settings, and `or` turns
    them into the default."""
    for v in vals:
        if v is not None:
            return v
    return None


def nsoran_params(config: NSGSimulationConfig,
                  engine_clamped: bool = True) -> dict:
    """Derive the ns-O-RAN scenario knobs from a platform config — cell/UE count,
    band, spatial scale, exact positions, per-gNB power — clamped to the engine's
    validated envelope (engine_envelope.py). Shared by the BATCH validation and the
    LIVE session so both drive the real engine with the user's ACTUAL scenario, not
    a fixed default. Bigger designs use the first n_gnb cells (+1 LTE hub on top)."""
    bss, ues = config.base_stations, config.ue_groups
    # `engine_clamped=False` drops the caps that exist ONLY because ns-3 is
    # underneath — GNB_MAX 16, UE_MAX 150, the per-cell density trigger — and
    # marks the payload so nothing can hand it to the engine afterwards. The
    # fast tier computes a window in closed form and has no such ceilings, and
    # inheriting them is how a comparison against an eighteen-cell reference
    # ends up silently missing two sectors. Everything else is IDENTICAL,
    # including the recentring and the placement guards, because the point of
    # sharing this function is that both tiers see one scene.
    n_gnb = clamp_gnb(len(bss)) if engine_clamped else max(1, len(bss))
    n_ue = (clamp_ue(sum(g.count for g in ues), n_gnb, config_bw_mhz(config),
                     config_numerology(config))
            if engine_clamped else max(1, sum(g.count for g in ues)))
    band = bss[0].radio.band if bss else None
    bw_mhz = clamp_bw_mhz(band.bandwidth_mhz) if band else 20.0
    # ONE shared translation for the whole scene (cells + UEs + buildings) so the
    # design's relative geometry survives the move into the engine's fixed area.
    gnb_cfg = [(b.position.x, b.position.y) for b in bss[:n_gnb]]
    cx, cy = _scene_centroid(
        gnb_cfg + [(g.spawn_position.x, g.spawn_position.y) for g in ues]
    )
    # ...then slide the whole scene off the engine's LTE anchor if a cell is on it.
    cx, cy = _clear_hub_centroid(gnb_cfg, cx, cy)
    gnb_scen = _apply_offset(gnb_cfg, cx, cy)
    isd_cell = round(_clamp(_layout_spread(
        [(b.position.x, b.position.y) for b in bss]) or 500.0, 150.0, 1800.0))
    bld_rects = _building_rects(config.buildings, cx, cy)
    # Two placement guards, in order: get the UEs out of any building (the engine's
    # outdoor mobility model refuses to start otherwise), then off any base station
    # (a zero-distance link is a log10(0)). The engine pins its LTE anchor at the
    # scene centre, so that counts as a base station too.
    # Order: place UEs around their spawn -> redistribute any single-cell
    # pile-up that would crash the engine -> evict from buildings -> off cells.
    bs_all = gnb_scen + [(_SCEN_CENTER, _SCEN_CENTER)]
    ue_scen = _separate_ues(
        _push_out_of_buildings(
            _rebalance_ue_cells(
                _ue_scenario_positions(ues, n_ue, cx, cy, _ue_spread_m(isd_cell)),
                gnb_scen),
            bld_rects),
        bs_all)
    # The two guards above can undo each other and the building push can fail
    # between close neighbours; this one checks the result and fixes what's left.
    ue_scen = _ensure_outdoor(ue_scen, bld_rects, bs_all)
    return {
        **({} if engine_clamped else {"_tier_b_only": True}),
        "n_gnb": n_gnb,
        "n_ue": n_ue,
        "freq_hz": (clamp_freq_mhz(band.frequency_mhz) * 1e6) if band else 3.5e9,
        "bw_hz": bw_mhz * 1e6,
        "isd_cell": isd_cell,
        "isd_ue": round(_clamp(_layout_spread([(g.spawn_position.x, g.spawn_position.y) for g in ues]) or 800.0, 150.0, 1800.0)),
        # Heights ride along as a third field — see _fmt_positions.
        "gnb_positions": _fmt_positions(
            gnb_scen, [b.position.z for b in bss[:n_gnb]]),
        "ue_positions": _fmt_positions(ue_scen, _ue_heights(ues, n_ue)),
        "gnb_powers": ";".join(
            f"{max(0.0, min(50.0, b.radio.tx_power_dbm)):.1f}" for b in bss[:n_gnb]
        ),
        # Level-4: real buildings → real LOS/NLOS in the engine.
        "buildings": _fmt_buildings(bld_rects),
        # Phase 2c: per-cell antenna panel. Orientation is only a real lever
        # with the directional element — see _gnb_antenna_specs.
        "gnb_antenna": _gnb_antenna_specs(bss[:n_gnb]),
        # Per-cell carrier, for the tier that can run more than one. Empty
        # for a single-band scene, and never forwarded to ns-3 — see
        # _gnb_band_specs.
        "gnb_bands": _gnb_band_specs(bss[:n_gnb]),
        "antenna_element": (_enum_str(getattr(
            config.settings, "antenna_element", None), "isotropic")
            if _enum_str(getattr(config.settings, "antenna_element", None), "isotropic")
            in ("isotropic", "3gpp", "cosine", "parabolic", "circular")
            else "isotropic"),
        # Phase 2c radio: AMC + HARQ, both real ns-3 attributes. The scheduler
        # is deliberately NOT passed — the fork's three alternatives are dead
        # code (see schema.py), so the platform always leaves the engine on its
        # working flex-TTI scheduler, which is also the only one that enforces
        # slice quotas.
        "amc_model": ("ShannonModel" if str(getattr(
            config.settings, "amc_model", "error_model") or "error_model") == "shannon"
            else "ErrorModel"),
        "amc_ber": round(_clamp(float(
            getattr(config.settings, "amc_target_ber", 1e-5) or 1e-5), 1e-9, 0.5), 9),
        "harq_enabled": "1" if getattr(config.settings, "harq_enabled", True) else "0",
        "harq_processes": max(1, min(200, int(
            getattr(config.settings, "harq_processes", 100) or 100))),
        # Fields that were in the schema and the UI from the start and never
        # reached ns-3 — the engine hardcoded each one. See the parity audit.
        "prop_scenario": _PROP_SCENARIO.get(
            getattr(config.settings, "scenario", None), "umi"),
        "shadowing": "1" if getattr(config.settings, "shadowing_enabled", True) else "0",
        # The engine defines NrNumerology2/3 only, so 0-6 in the schema was never
        # honest; clamp rather than pretend.
        "numerology": int(_clamp(
            getattr(band, "numerology", 2) if band else 2, 2, 3)),
        # rngRun already worked on the engine side — the platform simply never
        # sent it, which is what blocked multi-seed dataset generation.
        **({"rng_run": int(config.settings.random_seed)}
           if getattr(config.settings, "random_seed", None) is not None else {}),
        # KPM reporting cadence. Was fixed at 0.25 s (live) / 0.5 s (batch).
        # The upper bound is 2.0 because that is what the ENGINE accepts:
        # scenario-zero's GlobalValue is MakeDoubleChecker<double>(0.01, 2.0).
        # This clamp used to allow 5.0, so report_interval_ms above 2000 — a
        # value the schema calls legal (le=5000) — made ns-3 reject its own
        # command line, print usage and exit before the RAN ever started. The
        # run then came back `no_data` with ue_count 0 and no span, and nothing
        # said why: measured 2026-09-16, `Invalid command-line argument:
        # --indicationPeriodicity=5.0` in the sim log, zero [NSG-] lines, and an
        # xApp left resending Setup Requests into an empty RIC.
        "ind_period_s": round(_clamp(float(
            getattr(config.settings, "report_interval_ms", 500) or 500) / 1000.0,
            0.1, 2.0), 3),
        # How long the engine collects, which IS the run's simulated horizon.
        # Sent only when the scenario asked for one — omitted, the engine sizes
        # the window from the UE count, and that default is what every campaign
        # and every ordinary validation run should keep.
        **({"kpm_collect_s": int(_clamp(float(config.settings.kpm_collect_s),
                                        10, 14400))}
           if getattr(config.settings, "kpm_collect_s", None) else {}),
        # Mobility robustness / cell selection + the DynamicTtt curve. All plain
        # LteEnbRrc attributes; DynamicTtt is the DEFAULT handover mode and none
        # of its four parameters were reachable before.
        "outage_db": round(_clamp(float(
            getattr(config.settings, "outage_threshold_db", -5.0)), -30.0, 10.0), 1),
        # ns-3 takes QRxLevMin in the 3GPP TS 36.133 signalled UNIT (2 dB steps,
        # -70..-22 = -140..-44 dBm), not in dBm. Passing dBm straight through is
        # rejected outright by the attribute's checker and aborts the run before
        # ns-3 starts — which surfaces as an engine "no_data", not as a bad value.
        "qrxlevmin": int(_clamp(
            round(float(getattr(config.settings, "q_rx_lev_min_dbm", -140) or -140) / 2.0),
            -70, -22)),
        "ttt_min_ms": int(_clamp(getattr(config.settings, "ho_dyn_ttt_min_ms", 25), 1, 255)),
        "ttt_max_ms": int(_clamp(getattr(config.settings, "ho_dyn_ttt_max_ms", 150), 1, 255)),
        "ttt_diff_min_db": round(_clamp(float(
            getattr(config.settings, "ho_dyn_diff_min_db", 3.0)), 0.0, 30.0), 1),
        "ttt_diff_max_db": round(_clamp(float(
            getattr(config.settings, "ho_dyn_diff_max_db", 20.0)), 0.0, 60.0), 1),
        # Handover robustness timers — the two sides of the MRO trade-off. Plain
        # LteEnbRrc TimeValue attributes; the engine's own default is 45 ms.
        "ho_join_ms": round(_clamp(float(
            getattr(config.settings, "ho_joining_timeout_ms", 45.0) or 45.0),
            1.0, 5000.0), 1),
        "ho_leave_ms": round(_clamp(float(
            getattr(config.settings, "ho_leaving_timeout_ms", 45.0) or 45.0),
            1.0, 5000.0), 1),
        # Link-level error model. ONE field drives BOTH attributes on purpose:
        # ns-3 requires the AMC and the receiver to share an MCS table, and
        # letting them disagree is a footgun the platform can simply prevent.
        "error_model_type": _ERROR_MODEL.get(
            str(getattr(config.settings, "error_model", "lte_mi") or "lte_mi"),
            _ERROR_MODEL["lte_mi"]),
        # PHY / scheduler detail.
        "gnb_transient_ns": int(_clamp(
            getattr(config.settings, "gnb_transient_ns", 320000), 0, 10000000)),
        "gnb_noise_filter": "1" if getattr(
            config.settings, "gnb_noise_and_filter", False) else "0",
        "ue_mac_sinr_us": round(_clamp(float(
            getattr(config.settings, "ue_mac_sinr_period_us", 1.6)), 0.01, 1e4), 3),
        "fixed_tti": "1" if getattr(config.settings, "fixed_tti", False) else "0",
        # Transport network. X2 carries handover signalling, so its delay is part
        # of the real handover latency the 2b work measured over a perfect link.
        "x2_delay_ms": round(_clamp(float(
            getattr(config.settings, "x2_link_delay_ms", 1.0)), 0.0, 200.0), 3),
        "x2_gbps": round(_clamp(float(
            getattr(config.settings, "x2_link_gbps", 100.0)), 0.001, 400.0), 3),
        "s1u_delay_ms": round(_clamp(float(
            getattr(config.settings, "s1u_link_delay_ms", 1.0)), 0.0, 200.0), 3),
        "s1u_gbps": round(_clamp(float(
            getattr(config.settings, "s1u_link_gbps", 10.0)), 0.001, 400.0), 3),
        "s1u_mtu": int(_clamp(getattr(config.settings, "s1u_link_mtu", 2000), 576, 65535)),
        "s1ap_delay_ms": round(_clamp(float(
            getattr(config.settings, "s1ap_link_delay_ms", 15.0)), 0.0, 500.0), 3),
        "s1ap_gbps": round(_clamp(float(
            getattr(config.settings, "s1ap_link_gbps", 10.0)), 0.001, 400.0), 3),
        "x2_mtu": int(_clamp(getattr(config.settings, "x2_link_mtu", 10000), 576, 65535)),
        # No wall-loss / shadow-sigma params: BuildingsPropagationLossModel is
        # never instantiated by this scenario (see schema.py).
        "o2i_threshold": round(_clamp(float(
            getattr(config.settings, "o2i_threshold", 0.0)), 0.0, 1.0), 3),
        "o2i_low_loss": round(_clamp(float(
            getattr(config.settings, "o2i_low_loss_threshold", 1.0)), 0.0, 1.0), 3),
        # PHY/MAC timing budget.
        "harq_dl_timeout": int(_clamp(
            getattr(config.settings, "harq_dl_timeout", 20), 1, 200)),
        "tb_decode_us": int(_clamp(
            getattr(config.settings, "tb_decode_latency_us", 100), 1, 10000)),
        # ul_sched_delay deliberately not sent: UlSchedDelay>1 crashes the engine.
        # SVD beamforming solver cost. Only bites when beamforming_model='svd'.
        "svd_iters": int(_clamp(getattr(config.settings, "svd_max_iterations", 30), 1, 1000)),
        "svd_tol": float(_clamp(float(
            getattr(config.settings, "svd_tolerance", 1e-8)), 1e-15, 1.0)),
        "svd_cache": "1" if getattr(config.settings, "svd_use_cache", True) else "0",
        # Beamforming, control plane, and the KPM families collected. The KPM
        # toggles and ideal-RRC ride scenario GlobalValues, not attributes: the
        # scenario Config::SetDefault's all of them after cmd.Parse.
        "beamforming": _BEAMFORMING.get(
            str(getattr(config.settings, "beamforming_model", "svd") or "svd"),
            _BEAMFORMING["svd"]),
        "ideal_rrc": "1" if getattr(config.settings, "use_ideal_rrc", True) else "0",
        "pdsch_cqi": "1" if getattr(config.settings, "use_pdsch_for_cqi", False) else "0",
        "rrc_t300_ms": int(_clamp(getattr(config.settings, "rrc_t300_ms", 100), 10, 2000)),
        "kpm_du": "1" if getattr(config.settings, "kpm_report_du", True) else "0",
        "kpm_cu_up": "1" if getattr(config.settings, "kpm_report_cu_up", True) else "0",
        "kpm_cu_cp": "1" if getattr(config.settings, "kpm_report_cu_cp", True) else "0",
        # kpm_reduced deliberately not sent: the reduced PM container fails to
        # ASN.1-encode and aborts the run (see schema.py).
        # Channel realism. Blockage is the characteristic mmWave impairment and
        # ships OFF, so every run so far has been optimistic about link stability.
        "blockage": "1" if getattr(config.settings, "blockage_enabled", False) else "0",
        "blocker_speed": round(_clamp(float(
            getattr(config.settings, "blocker_speed_mps", 1.0)), 0.01, 30.0), 2),
        "n_blockers": int(_clamp(
            getattr(config.settings, "non_self_blocking_count", 4), 0, 20)),
        "portrait_mode": "1" if getattr(config.settings, "portrait_mode", True) else "0",
        "v_scatt": round(_clamp(float(
            getattr(config.settings, "scatterer_speed_mps", 0.0)), 0.0, 50.0), 2),
        "o2i_loss": "1" if getattr(
            config.settings, "building_penetration_loss", True) else "0",
        "channel_update_ms": round(_clamp(float(
            getattr(config.settings, "channel_update_ms", 100.0)), 1.0, 10000.0), 1),
        # RLC. rlc_buffer_mb rides the scenario's own bufferSize GlobalValue,
        # because the scenario Config::SetDefault's MaxTxBufferSize from it after
        # cmd.Parse and would overwrite an --ns3:: argument.
        "rlc_am": "1" if getattr(config.settings, "rlc_am_enabled", False) else "0",
        "rlc_buffer_mb": int(_clamp(getattr(config.settings, "rlc_buffer_mb", 10), 1, 1000)),
        "rlc_reorder_ms": round(_clamp(float(
            getattr(config.settings, "rlc_reordering_timer_ms", 1.0)), 0.01, 1000.0), 2),
        "rlc_poll_ms": round(_clamp(float(
            getattr(config.settings, "rlc_poll_retransmit_ms", 2.0)), 0.01, 1000.0), 2),
        "rlc_status_ms": round(_clamp(float(
            getattr(config.settings, "rlc_status_prohibit_ms", 1.0)), 0.01, 1000.0), 2),
        # PHY/MAC on the mmWave DATA PATH. The LTE namesakes of these would only
        # touch the idle anchor cell — every UE is dual-connected and all user
        # traffic rides the mmWave gNBs.
        "ue_nf_db": round(_clamp(float(
            getattr(config.settings, "ue_noise_figure_db", 5.0)), 0.0, 20.0), 2),
        "gnb_nf_db": round(_clamp(float(
            getattr(config.settings, "gnb_noise_figure_db", 5.0)), 0.0, 20.0), 2),
        "ue_tx_dbm": round(_clamp(float(
            getattr(config.settings, "ue_tx_power_dbm", 30.0)), -20.0, 40.0), 1),
        "ue_outage_db": round(_clamp(float(
            getattr(config.settings, "ue_outage_threshold_db", -5.0)), -30.0, 10.0), 1),
        "ue_n310": int(_clamp(getattr(config.settings, "ue_n310", 2), 1, 20)),
        "cqi_period_ms": int(_clamp(
            getattr(config.settings, "cqi_report_period_ms", 10), 1, 100)),
        "cqi_timer_ms": int(_clamp(
            getattr(config.settings, "cqi_timer_threshold_ms", 100), 1, 1000)),
        "sinr_period_us": int(_clamp(
            getattr(config.settings, "sinr_estimate_period_us", 1600), 100, 100000)),
        "ue_sinr_period_us": round(_clamp(float(
            getattr(config.settings, "ue_sinr_estimate_period_us", 25.6)), 1.0, 1e4), 2),
        "sym_per_slot": int(_clamp(getattr(config.settings, "sym_per_slot", 6), 1, 14)),
        "ra_preambles": int(_clamp(getattr(config.settings, "ra_preambles", 50), 1, 64)),
        "ra_trans_max": int(_clamp(
            getattr(config.settings, "ra_preamble_trans_max", 50), 1, 200)),
        "ra_resp_window": int(_clamp(
            getattr(config.settings, "ra_response_window", 3), 1, 20)),
        # data_err_model deliberately not sent: disabling the error model crashes
        # the engine (see schema.py). The env var stays for direct engine use.
        # Flexible-TTI has no configured frame pattern, so restricting the
        # scheduler to one direction is the real DL/UL control this MAC offers.
        "sched_dl_only": "1" if getattr(
            config.settings, "sched_direction", "both") == "dl_only" else "0",
        "sched_ul_only": "1" if getattr(
            config.settings, "sched_direction", "both") == "ul_only" else "0",
        # MCS pinning is two attributes: the flag and the value. Only sent when
        # the config asks, so AMC stays in charge by default.
        **({"fixed_mcs_dl": int(_clamp(config.settings.fixed_mcs_dl, 0, 28))}
           if getattr(config.settings, "fixed_mcs_dl", None) is not None else {}),
        **({"fixed_mcs_ul": int(_clamp(config.settings.fixed_mcs_ul, 0, 28))}
           if getattr(config.settings, "fixed_mcs_ul", None) is not None else {}),
        # RU power profile — only sent when overridden, so the engine's built-in
        # model stays in charge by default.
        **{k: round(_clamp(float(v), 0.01, 2000.0), 2)
           for k, v in (("ru_tx_a", getattr(config.settings, "ru_tx_current_a", None)),
                        ("ru_rx_a", getattr(config.settings, "ru_rx_current_a", None)),
                        ("ru_idle_a", getattr(config.settings, "ru_idle_current_a", None)))
           if v is not None},
        # Level-5: per-UE slice (5QI) + DL demand → slices really load the RAN.
        "ue_slices": _ue_slice_specs(ues, n_ue),
        # Config-driven initial slice partitioning. The live E2 control path
        # still overrides it at runtime; this is where the run STARTS.
        "slice_quotas": _slice_policy_spec(config),
        # The rest of LteEnbRrc: measurement smoothing and the connection
        # timers. srs_periodicity is a TABLE INDEX, not a duration — ns-3 looks
        # it up in TS 36.213 Table 8.2-1, so the schema pins it to that set.
        "rsrp_filter_coeff": int(_clamp(int(getattr(
            config.settings, "rsrp_filter_coefficient", 4) or 0), 0, 19)),
        "rsrq_filter_coeff": int(_clamp(int(getattr(
            config.settings, "rsrq_filter_coefficient", 4) or 0), 0, 19)),
        "conn_req_timeout_ms": round(_clamp(float(getattr(
            config.settings, "connection_request_timeout_ms", 15.0) or 15.0), 1.0, 1000.0), 3),
        "conn_setup_timeout_ms": round(_clamp(float(getattr(
            config.settings, "connection_setup_timeout_ms", 150.0) or 150.0), 1.0, 5000.0), 3),
        "conn_rej_timeout_ms": round(_clamp(float(getattr(
            config.settings, "connection_rejected_timeout_ms", 30.0) or 30.0), 1.0, 5000.0), 3),
        "srs_periodicity": int(getattr(config.settings, "srs_periodicity", 320) or 0)
        if int(getattr(config.settings, "srs_periodicity", 320) or 0)
        in (0, 2, 5, 10, 20, 40, 80, 160, 320) else 320,
        "sib_periodicity_ms": round(_clamp(float(getattr(
            config.settings, "system_information_periodicity_ms", 5.0) or 5.0), 1.0, 1000.0), 3),
        "default_tx_mode": int(_clamp(int(getattr(
            config.settings, "default_transmission_mode", 0) or 0), 0, 6)),
        "report_all_ue_meas": "1" if getattr(
            config.settings, "report_all_ue_meas", True) else "0",
        # Anomaly injection: faults staged inside the running simulation.
        "gnb_faults": _fault_spec(config, bss[:n_gnb]),
        "admit_handover": "1" if getattr(
            config.settings, "admit_handover_request", True) else "0",
        # MRO: handover SINR margin + per-UE walk speeds. Without these the
        # engine hardcoded margin 3 dB / speed 2-4 m/s, so the config's
        # mobility was a silent fake lever.
        "ho_sinr_db": round(_clamp(float(
            getattr(config.settings, "ho_sinr_margin_db", 3.0) or 3.0), 1.0, 20.0), 1),
        # HO trigger mode + time-to-trigger — real LteEnbRrc levers (no rebuild:
        # handoverMode is a scenario GlobalValue, FixedTttValue a direct ns-3 attr).
        "ho_mode": str(getattr(config.settings, "handover_mode", "DynamicTtt") or "DynamicTtt"),
        "ho_ttt_ms": max(1, min(255, int(getattr(config.settings, "ho_ttt_ms", 110) or 110))),
        "ue_speeds": _ue_speed_specs(ues, n_ue),
        # Phase 2b mobility: waypoint paths (the lever that actually crosses a
        # cell boundary) + the 3GPP measurement-event layer. ho_check_period_ms
        # is the load-bearing one: ns-O-RAN upstream disabled the RRC's periodic
        # handover re-evaluation, so with 0 the RAN decides once at t=0 and no
        # amount of motion can ever hand a UE over.
        "ue_waypoints": _ue_waypoint_specs(ues, n_ue, cx, cy, ue_scen,
                                           getattr(config.settings, "duration_s", 180) or 180),
        "ho_check_ms": max(0, min(60000, int(
            getattr(config.settings, "ho_check_period_ms", 100) or 0))),
        "ho_a3_entry": "1" if getattr(config.settings, "ho_a3_entry", True) else "0",
        "ho_hyst_db": round(_clamp(float(
            getattr(config.settings, "ho_hysteresis_db", 0.0) or 0.0), 0.0, 30.0), 1),
        # -1000 is the engine's "disabled" sentinel for the A2 threshold.
        # `or` would fold the legitimate value 0.0 dB into that sentinel, so
        # "hand over only once the serving cell is at 0 dB" silently became
        # "hand over whenever a neighbour is better" — the loosest setting
        # there is, from the field that asks for one of the strictest.
        "ho_a2_db": round(_clamp(float(
            _first_not_none(getattr(config.settings, "ho_a2_threshold_db", None),
                            -1000.0)), -1000.0, 30.0), 1),
        # Phase 2a energy: per-cell RU sleep profiles + the controller's
        # network-wide thresholds. Empty spec => no sleep management at all, so
        # a config that doesn't ask for it runs exactly as before.
        **_sleep_params(config, bss[:n_gnb]),
        # Not an engine knob (the engine ignores unknown keys): the shared scene
        # centroid, so the live proxy can convert the engine's scenario-frame UE
        # positions back into CONFIG coordinates for the map/flow overlays.
        "_scene_center": [round(cx, 1), round(cy, 1)],
    }
