from pathlib import Path

path = Path("nsg_ai/main.py")
src = path.read_text(encoding="utf-8")
nl = "\r\n" if "\r\n" in src[:2000] else "\n"

# --- Patch 1: endpoint signature + _sim_job çağrısına tier ekle ---
old = '''async def sim_run(config: NSGSimulationConfig, frames: int = 80,
                  wall_cap_s: float = 900.0, partition_groups: int = 1,
                  principal: Principal = Depends(require_user)) -> dict:'''

new = '''async def sim_run(config: NSGSimulationConfig, frames: int = 80,
                  wall_cap_s: float = 900.0, partition_groups: int = 1,
                  tier: str = "slow",
                  principal: Principal = Depends(require_user)) -> dict:'''

old = old.replace("\n", nl); new = new.replace("\n", nl)
assert src.count(old) == 1, f"signature: {src.count(old)}"
src = src.replace(old, new, 1)

# --- Patch 2: _sim_job çağrısına tier=tier ekle ---
old2 = '''    asyncio.create_task(_sim_job(run_id, config, params, frames,
                                 wall_cap_s=wall_cap_s,
                                 partition_groups=partition_groups))'''
new2 = '''    asyncio.create_task(_sim_job(run_id, config, params, frames,
                                 wall_cap_s=wall_cap_s,
                                 partition_groups=partition_groups,
                                 tier=tier))'''
old2 = old2.replace("\n", nl); new2 = new2.replace("\n", nl)
assert src.count(old2) == 1, f"call: {src.count(old2)}"
src = src.replace(old2, new2, 1)

# --- Patch 3: response'a tier ekle (istemci doğrulayabilsin) ---
old3 = '''    return {"run_id": run_id, "status": "running", "frames_target": frames,
            "wall_cap_s": wall_cap_s, "partition_groups": partition_groups}'''
new3 = '''    return {"run_id": run_id, "status": "running", "frames_target": frames,
            "wall_cap_s": wall_cap_s, "partition_groups": partition_groups,
            "tier": tier}'''
old3 = old3.replace("\n", nl); new3 = new3.replace("\n", nl)
assert src.count(old3) == 1, f"response: {src.count(old3)}"
src = src.replace(old3, new3, 1)

path.write_text(src, encoding="utf-8")
print("OK: /sim/run'a tier parametresi eklendi")
