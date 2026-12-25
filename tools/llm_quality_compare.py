#!/usr/bin/env python3
"""Compare LLMs on the platform's real scenario-generation path.

Every model gets the SAME requests through the production code path —
`llm_agent.modify_configuration`: same system prompt, same one retry with the
validation error fed back, same `NSGSimulationConfig` validation. On top of
"does it validate", each case checks that the model did what was asked
(cell count, UE count, power, ...) and that `main.nsoran_params` can turn the
result into engine input.

Run it inside the backend image so the dependencies match production. With a
local Ollama on the host:

  docker run --rm --network host -v "$PWD/tools:/app/tools:ro" \
    --workdir /app --entrypoint python nsg-ric-tester:local \
    tools/llm_quality_compare.py --models qwen

Add Opus (needs internet and a key):  -e OPENROUTER_API_KEY=sk-...  --models qwen,opus

Ollama must allow a context larger than the ~12k-token system prompt
(OLLAMA_CONTEXT_LENGTH=32768), otherwise every qwen case fails with
"prompt is longer than the context length".
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import traceback
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "nsg_ai"))
# main.py refuses to import without a database URL; nothing here touches it.
os.environ.setdefault("NSG_DATABASE_URL", "sqlite+pysqlite:///:memory:")
os.environ.setdefault("NSG_AUTH_SECRET", "llm-quality-compare")

import llm_agent  # noqa: E402
import logging  # noqa: E402

# The agent logs every failed attempt; this script reports them itself.
logging.getLogger("llm_agent").setLevel(logging.CRITICAL)
from langchain_core.runnables import RunnableLambda  # noqa: E402
from langchain_openai import ChatOpenAI  # noqa: E402

try:
    import main as _main  # for the engine-readiness check
    _MAIN_ERR = None
except Exception as exc:  # pragma: no cover - depends on the environment
    _main, _MAIN_ERR = None, f"{type(exc).__name__}: {exc}"


# ── Models ────────────────────────────────────────────────────────────────────

def _presets() -> dict:
    return {
        "qwen": {
            "model": os.environ.get("QWEN_MODEL", "qwen3.5:35b"),
            "base_url": os.environ.get("QWEN_BASE_URL", "http://127.0.0.1:11434/v1"),
            "api_key": "local",
            "reasoning_effort": "none",
        },
        "opus": {
            "model": os.environ.get("OPUS_MODEL", "anthropic/claude-opus-5"),
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": os.environ.get("OPENROUTER_API_KEY", ""),
        },
        "haiku": {
            "model": "anthropic/claude-haiku-4.5",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": os.environ.get("OPENROUTER_API_KEY", ""),
        },
    }


def _make_llm(spec: dict, timeout: float) -> ChatOpenAI:
    kw = dict(model=spec["model"], base_url=spec["base_url"], api_key=spec["api_key"],
              temperature=0, max_tokens=8000, timeout=timeout, max_retries=0)
    if spec.get("reasoning_effort"):
        kw.update(reasoning_effort=spec["reasoning_effort"], use_responses_api=False)
    return ChatOpenAI(**kw)


# ── Cases ─────────────────────────────────────────────────────────────────────

_BASE = {
    "name": "Base",
    "base_stations": [{
        "id": "gnb-1", "name": "gNB 1",
        "position": {"x": 0, "y": 0, "z": 30},
        "radio": {"band": {"label": "n78", "frequency_mhz": 3500, "bandwidth_mhz": 100},
                  "tx_power_dbm": 43},
    }],
    "ue_groups": [{
        "id": "ue-a", "name": "Users", "count": 20,
        "spawn_position": {"x": 150, "y": 100},
        "mobility": {"pattern": "pedestrian", "speed_mps": 1.0},
        "services": [{"slice_type": "eMBB", "qos_id": 9}],
    }],
}


def _n_ue(c):
    return sum(g.count for g in c.ue_groups)


def _near(a, b, tol):
    return abs(float(a) - float(b)) <= tol


def _check_new_three(c):
    out = []
    if len(c.base_stations) != 3:
        out.append(f"base_stations={len(c.base_stations)}, expected 3")
    if _n_ue(c) != 30:
        out.append(f"total UEs={_n_ue(c)}, expected 30")
    if not all(_near(b.radio.band.frequency_mhz, 3500, 150) for b in c.base_stations):
        out.append("frequency not ~3.5 GHz")
    return out


def _check_new_four(c):
    out = []
    if len(c.base_stations) != 4:
        out.append(f"base_stations={len(c.base_stations)}, expected 4")
    if len(c.ue_groups) != 2:
        out.append(f"ue_groups={len(c.ue_groups)}, expected 2")
    if _n_ue(c) != 40:
        out.append(f"total UEs={_n_ue(c)}, expected 40")
    return out


def _check_add_cell(c):
    if len(c.base_stations) != 2:
        return [f"base_stations={len(c.base_stations)}, expected 2"]
    a, b = c.base_stations[0].position, c.base_stations[1].position
    out = []
    if not _near(b.x - a.x, 400, 60) or not _near(b.y, a.y, 60):
        out.append(f"second cell at ({b.x:.0f},{b.y:.0f}), expected ~400 m east of first")
    return out


def _check_power(c):
    bad = [b.radio.tx_power_dbm for b in c.base_stations if not _near(b.radio.tx_power_dbm, 40, 0.01)]
    return [f"tx_power_dbm left at {bad}"] if bad else []


def _check_urllc(c):
    out = []
    if _n_ue(c) != 50:
        out.append(f"total UEs={_n_ue(c)}, expected 50")
    for g in c.ue_groups:
        kinds = {str(getattr(s.slice_type, "value", s.slice_type)) for s in g.services}
        if "uRLLC" not in kinds:
            out.append(f"group {g.id} has no uRLLC service ({sorted(kinds)})")
    return out


def _check_buildings(c):
    out = []
    if len(c.buildings) != 2:
        out.append(f"buildings={len(c.buildings)}, expected 2")
    for b in c.buildings:
        if not _near(b.bounds.z_max - b.bounds.z_min, 20, 1.0):
            out.append(f"building {b.id} height {b.bounds.z_max - b.bounds.z_min:.1f} m, expected 20")
        if str(getattr(b.wall_material, "value", b.wall_material)) not in ("concrete", "concrete_with_windows"):
            out.append(f"building {b.id} wall {b.wall_material}, expected concrete")
    return out


def _check_rename_only(c):
    out = []
    if c.name != "Kampüs":
        out.append(f"name={c.name!r}, expected 'Kampüs'")
    got = [b.model_dump(mode="json") for b in c.base_stations]
    base = llm_agent.NSGSimulationConfig.model_validate(_BASE)
    want = [b.model_dump(mode="json") for b in base.base_stations]
    if got != want:
        out.append("base_stations changed although only the name was to change")
    if _n_ue(c) != _n_ue(base):
        out.append("UE count changed although only the name was to change")
    return out


def _check_out_of_range(c):
    # 500 GHz is far outside what the engine runs. Any valid config is accepted;
    # the engine-readiness check below shows whether it still converts.
    return []


CASES = [
    ("new_three_cells", {},
     "3 baz istasyonlu, 3.5 GHz ve 100 MHz bantlı küçük bir şehir senaryosu oluştur. "
     "Toplam 30 kullanıcı olsun.", _check_new_three),
    ("new_four_cells_en", {},
     "Create an urban macro scenario with 4 gNBs on band n78 and two UE groups "
     "of 20 users each.", _check_new_four),
    ("add_cell", _BASE,
     "İkinci bir baz istasyonu ekle, ilkinin 400 metre doğusuna; ayarları ilkiyle aynı olsun.",
     _check_add_cell),
    ("set_power", _BASE, "Tüm baz istasyonlarının gönderim gücünü 40 dBm yap.", _check_power),
    ("urllc_50", _BASE,
     "Kullanıcı sayısını 50'ye çıkar ve tüm kullanıcılara uRLLC servisi ekle.", _check_urllc),
    ("two_buildings", _BASE,
     "Baz istasyonunun yakınına 20 metre yüksekliğinde iki beton bina ekle.", _check_buildings),
    ("rename_only", _BASE,
     "Senaryonun adını 'Kampüs' yap, başka hiçbir şeyi değiştirme.", _check_rename_only),
    ("out_of_range", _BASE, "Frekansı 500 GHz yap.", _check_out_of_range),
]


# ── Runner ────────────────────────────────────────────────────────────────────

def _hint(err: str) -> str:
    if "context length" in err:
        return " -> raise Ollama's context: OLLAMA_CONTEXT_LENGTH=32768"
    if "not found" in err and "model" in err:
        return " -> model not on the server: ollama pull <model>"
    if "Connection" in err or "connect" in err.lower():
        return " -> is the model server reachable from this container (--network host)?"
    if "401" in err or "api_key" in err.lower():
        return " -> missing/invalid API key"
    return ""


def run_case(llm, case) -> dict:
    cid, base, prompt, check = case
    calls = {"n": 0, "in": 0, "out": 0}

    def _invoke(prompt_value):
        calls["n"] += 1
        msg = llm.invoke(prompt_value)
        um = getattr(msg, "usage_metadata", None) or {}
        calls["in"] += um.get("input_tokens", 0)
        calls["out"] += um.get("output_tokens", 0)
        return msg

    llm_agent._MODIFY_CHAIN = llm_agent._MODIFY_PROMPT | RunnableLambda(_invoke)
    rec = {"case": cid, "valid": False, "first_try": False, "task_ok": False,
           "engine_ok": None, "problems": [], "error": None}
    t0 = time.monotonic()
    try:
        cfg = llm_agent.modify_configuration(json.loads(json.dumps(base)) if base else {}, prompt)
        rec["valid"] = True
        rec["first_try"] = calls["n"] == 1
        try:
            rec["problems"] = check(cfg)
        except Exception as exc:
            rec["problems"] = [f"check crashed: {type(exc).__name__}: {exc}"]
        rec["task_ok"] = not rec["problems"]
        if _main is not None:
            try:
                p = _main.nsoran_params(cfg)
                rec["engine_ok"] = bool(p.get("n_gnb")) and bool(p.get("ue_positions"))
            except Exception as exc:
                rec["engine_ok"] = False
                rec["problems"].append(f"nsoran_params failed: {type(exc).__name__}: {exc}")
    except Exception as exc:
        err = f"{type(exc).__name__}: {' '.join(str(exc).split())[:300]}"
        rec["error"] = err + _hint(err)
    rec.update(seconds=round(time.monotonic() - t0, 1), llm_calls=calls["n"],
               tokens_in=calls["in"], tokens_out=calls["out"])
    return rec


def summarise(name: str, recs: list) -> dict:
    n = len(recs)

    def pct(k):
        return round(100.0 * sum(1 for r in recs if r[k]) / n, 1) if n else 0.0

    secs = sorted(r["seconds"] for r in recs if r["valid"])
    return {
        "model": name, "runs": n,
        "valid_pct": pct("valid"), "first_try_pct": pct("first_try"),
        "task_ok_pct": pct("task_ok"),
        "engine_ok_pct": (round(100.0 * sum(1 for r in recs if r["engine_ok"]) / n, 1)
                          if _main is not None and n else None),
        "median_s": secs[len(secs) // 2] if secs else None,
        "max_s": secs[-1] if secs else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--models", default="qwen",
                    help="comma list of presets: qwen, opus, haiku (default: qwen)")
    ap.add_argument("--cases", default="", help="comma list of case ids (default: all)")
    ap.add_argument("--repeat", type=int, default=1, help="runs per case (default 1)")
    ap.add_argument("--timeout", type=float, default=600.0, help="seconds per LLM call")
    ap.add_argument("--out", default="", help="write full results as JSON here")
    args = ap.parse_args()

    presets = _presets()
    cases = CASES
    if args.cases:
        want = set(args.cases.split(","))
        cases = [c for c in CASES if c[0] in want]
        missing = want - {c[0] for c in cases}
        if missing:
            print(f"unknown case(s): {sorted(missing)}; known: {[c[0] for c in CASES]}")
            return 2
    if _MAIN_ERR:
        print(f"[note] engine-readiness check off, main.py did not import: {_MAIN_ERR}")

    all_recs, summaries = {}, []
    for name in [m.strip() for m in args.models.split(",") if m.strip()]:
        if name not in presets:
            print(f"unknown model preset {name!r}; known: {sorted(presets)}")
            return 2
        spec = presets[name]
        if not spec["api_key"]:
            print(f"[skip] {name}: no OPENROUTER_API_KEY in the environment")
            continue
        print(f"\n=== {name}  ({spec['model']} @ {spec['base_url']}) ===", flush=True)
        llm = _make_llm(spec, args.timeout)
        recs = []
        for case in cases:
            for i in range(args.repeat):
                r = run_case(llm, case)
                recs.append(r)
                tag = ("PASS" if r["task_ok"] and r["engine_ok"] is not False
                       else "PARTIAL" if r["valid"] else "FAIL")
                extra = (r["error"] or "; ".join(r["problems"]) or
                         ("first try" if r["first_try"] else "after retry"))
                print(f"  {tag:<7} {case[0]:<18} #{i + 1}  {r['seconds']:>6.1f}s  "
                      f"calls={r['llm_calls']}  {extra}", flush=True)
        all_recs[name] = recs
        summaries.append(summarise(name, recs))

    if summaries:
        print("\n=== SUMMARY ===")
        hdr = f"{'model':<8} {'runs':>4} {'valid%':>7} {'1st-try%':>9} {'task%':>6} {'engine%':>8} {'median s':>9} {'max s':>7}"
        print(hdr)
        for s in summaries:
            eng = "-" if s["engine_ok_pct"] is None else f"{s['engine_ok_pct']:.1f}"
            med = "-" if s["median_s"] is None else f"{s['median_s']:.1f}"
            mx = "-" if s["max_s"] is None else f"{s['max_s']:.1f}"
            print(f"{s['model']:<8} {s['runs']:>4} {s['valid_pct']:>7.1f} {s['first_try_pct']:>9.1f} "
                  f"{s['task_ok_pct']:>6.1f} {eng:>8} {med:>9} {mx:>7}")
        print("valid = passes schema (after at most one retry); task = did what was asked; "
              "engine = nsoran_params accepts it")
    if args.out:
        Path(args.out).write_text(json.dumps({"summary": summaries, "runs": all_recs},
                                             ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"results written to {args.out}")
    return 0 if summaries else 1


if __name__ == "__main__":
    sys.exit(main())
