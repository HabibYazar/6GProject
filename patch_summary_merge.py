from pathlib import Path

path = Path("nsg_ai/main.py")
src = path.read_text(encoding="utf-8")
nl = "\r\n" if "\r\n" in src[:2000] else "\n"

# Anchor: 8 bosluk (try > summary), devam satirlari 12 bosluk
old = '''        summary = summarise_batch_frames(
            res["frames"], res.get("fault_events"),
            len(getattr(config, "anomalies", None) or []))'''
new = '''        summary = summarise_batch_frames(
            res["frames"], res.get("fault_events"),
            len(getattr(config, "anomalies", None) or []))
        # KPM health: runs has no metric_health column, so it lives inside
        # the summary jsonb where the UI and the campaign scorer can read it.
        if res.get("metric_health"):
            summary = {**(summary or {}),
                       "metric_health": res["metric_health"]}'''

old = old.replace("\n", nl); new = new.replace("\n", nl)
count = src.count(old)
if count != 1:
    print(f"FAIL: summary anchor: {count} eslesme")
    # Debug icin ilk gecisi goster
    idx = src.find("summary = summarise_batch_frames")
    if idx >= 0:
        print(f"Debug: konum {idx}, cevre:")
        print(repr(src[idx-20:idx+180]))
    raise SystemExit(1)

src = src.replace(old, new, 1)
print("OK: metric_health -> summary icine gomuldu")

# Top-level metric_health'i kaldir (opsiyonel, hata verirse devam et)
old2 = '''            "error": res.get("error"),
            "metric_health": res.get("metric_health"),
            "n_frames": res["n_frames"],'''
new2 = '''            "error": res.get("error"),
            "n_frames": res["n_frames"],'''
old2 = old2.replace("\n", nl); new2 = new2.replace("\n", nl)
if src.count(old2) == 1:
    src = src.replace(old2, new2, 1)
    print("OK: top-level metric_health kaldirildi")
else:
    print(f"SKIP: top-level anchor bulunamadi ({src.count(old2)} eslesme)")

path.write_text(src, encoding="utf-8")
print("BITTI")
