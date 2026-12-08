"""Sprint 2 Task 2: kpm_health entegrasyonu.
Idempotent - tekrar calistirilabilir. Hata olursa hangi patch'in patladigini soyler.
"""
from pathlib import Path
import sys


def patch(path, old, new, desc, sentinel=None):
    p = Path(path)
    with open(p, "r", encoding="utf-8", newline="") as f:
        src = f.read()
    nl = "\r\n" if "\r\n" in src[:2000] else "\n"
    old_n = old.replace("\r", "").replace("\n", nl)
    new_n = new.replace("\r", "").replace("\n", nl)
    if sentinel and sentinel in src:
        print(f"  SKIP  {desc}")
        return True
    cnt = src.count(old_n)
    if cnt != 1:
        print(f"  FAIL  {desc}: beklenen 1 eslesme, bulunan {cnt}")
        print(f"        Aranan: {old_n[:150]!r}")
        return False
    src = src.replace(old_n, new_n, 1)
    with open(p, "w", encoding="utf-8", newline="") as f:
        f.write(src)
    print(f"  OK    {desc}")
    return True


ok = True

# ---- P1a: tier_b.py import ----
ok &= patch(
    "nsg_ai/tier_b.py",
    "\ndef _parse_buildings(spec: str)",
    "from kpm_health import clean_samples, caveats_for\n\n\ndef _parse_buildings(spec: str)",
    "P1a: tier_b.py import",
    sentinel="from kpm_health import clean_samples, caveats_for",
)

# ---- P1b: tier_b.py frame() health block ----
P1B_OLD = '''    for pw in cell_power:
        samples.setdefault("PEE.AvgPower", []).append(round(pw, 1))
        samples.setdefault("PEE.Energy", []).append(round(pw * win, 1))
    measurements = {'''
P1B_NEW = '''    for pw in cell_power:
        samples.setdefault("PEE.AvgPower", []).append(round(pw, 1))
        samples.setdefault("PEE.Energy", []).append(round(pw * win, 1))
    # --- KPM health: wrapped/underflowed samples dropped BEFORE stats ---
    metric_health: dict = {}
    for name in list(samples):
        kept, dropped = clean_samples(name, samples[name])
        if dropped:
            entry = {"dropped": dropped, **caveats_for([name])}
            if not kept:
                del samples[name]
                entry["all_dropped"] = True
            else:
                samples[name] = kept
            metric_health[name] = entry
    measurements = {'''
ok &= patch(
    "nsg_ai/tier_b.py", P1B_OLD, P1B_NEW,
    "P1b: tier_b.py health block",
    sentinel="# --- KPM health: wrapped/underflowed samples dropped BEFORE stats ---",
)

# ---- P1c: tier_b.py frame() return ----
P1C_OLD = '''        "measurements": measurements,
        "ue_ids": sorted(links),'''
P1C_NEW = '''        "measurements": measurements,
        "metric_health": metric_health or None,
        "ue_ids": sorted(links),'''
ok &= patch(
    "nsg_ai/tier_b.py", P1C_OLD, P1C_NEW,
    "P1c: tier_b.py return field",
    sentinel='"metric_health": metric_health or None,',
)

# ---- P2a: main.py aggregation ----
P2A_OLD = '''                fired.append(f"[NSG-FAULT] {ev} at sim_t={f['sim_t']:g}")
    return {
        "status": "ok", "error": None, "frames": got, "n_frames": len(got),'''
P2A_NEW = '''                fired.append(f"[NSG-FAULT] {ev} at sim_t={f['sim_t']:g}")
    # KPM health aggregated across the whole run.
    health: dict = {}
    for f in got:
        for name, info in (f.get("metric_health") or {}).items():
            agg = health.setdefault(name, {"dropped": 0, "caveats": {}})
            agg["dropped"] += int(info.get("dropped", 0))
            for k, v in info.items():
                if k not in ("dropped", "all_dropped"):
                    agg["caveats"][k] = v
            if info.get("all_dropped"):
                agg["all_dropped_frames"] = agg.get("all_dropped_frames", 0) + 1
    return {
        "status": "ok", "error": None, "frames": got, "n_frames": len(got),
        "metric_health": health or None,'''
ok &= patch(
    "nsg_ai/main.py", P2A_OLD, P2A_NEW,
    "P2a: main.py aggregation",
    sentinel="# KPM health aggregated across the whole run.",
)

# ---- P2b: main.py dataset field ----
P2B_OLD = '''            "requested": _SIM_RUNS[run_id]["requested"],
            "status": res["status"],
            "error": res.get("error"),'''
P2B_NEW = '''            "requested": _SIM_RUNS[run_id]["requested"],
            "status": res["status"],
            "error": res.get("error"),
            "metric_health": res.get("metric_health"),'''
ok &= patch(
    "nsg_ai/main.py", P2B_OLD, P2B_NEW,
    "P2b: main.py dataset field",
    sentinel='"metric_health": res.get("metric_health"),',
)

print()
if ok:
    print(">>> TUM PATCH'LER BASARIYLA UYGULANDI <<<")
    sys.exit(0)
else:
    print(">>> BAZI PATCH'LER PATLADI - yukariya bak <<<")
    sys.exit(1)
