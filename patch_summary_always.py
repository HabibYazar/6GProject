from pathlib import Path

path = Path("nsg_ai/main.py")
src = path.read_text(encoding="utf-8")
nl = "\r\n" if "\r\n" in src[:2000] else "\n"

# ---- 1) Zaten merge var mi? ----
if 'summary = {**(summary or {})' in src:
    print("SKIP: summary merge zaten var")
    raise SystemExit(0)

# ---- 2) Eski/yanlis merge kaldi mi temizle (if'li versiyon) ----
old_if = '''        # KPM health: runs has no metric_health column, so it lives inside
        # the summary jsonb where the UI and the campaign scorer can read it.
        if res.get("metric_health"):
            summary = {**(summary or {}),
                       "metric_health": res["metric_health"]}'''
old_if_n = old_if.replace("\n", nl)
if src.count(old_if_n) == 1:
    src = src.replace(old_if_n, "", 1)
    print("CLEAN: eski if'li merge kaldirildi")

# ---- 3) summary anchor (8 bosluk girinti, try blogu icinde) ----
anchor = '''        summary = summarise_batch_frames(
            res["frames"], res.get("fault_events"),
            len(getattr(config, "anomalies", None) or []))'''
anchor_n = anchor.replace("\n", nl)

cnt = src.count(anchor_n)
if cnt != 1:
    print(f"FAIL: summary anchor {cnt} eslesme (1 beklenir)")
    idx = src.find("summary = summarise_batch_frames")
    if idx >= 0:
        print("Debug:", repr(src[idx-30:idx+200]))
    raise SystemExit(1)

replacement = anchor + '''

        # KPM health: runs has no metric_health column, so it lives in the
        # summary jsonb. Always present — `null` means "checked, clean"; a
        # dict means "these samples were dropped, with caveats".
        summary = {**(summary or {}),
                   "metric_health": res.get("metric_health")}'''
replacement_n = replacement.replace("\n", nl)

src = src.replace(anchor_n, replacement_n, 1)
print("OK: summary'ye metric_health her zaman ekleniyor")

# ---- 4) Top-level metric_health'i dataset'ten kaldir (artik gereksiz) ----
old_top = '''            "error": res.get("error"),
            "metric_health": res.get("metric_health"),
            "n_frames": res["n_frames"],'''
old_top_n = old_top.replace("\n", nl)
if src.count(old_top_n) == 1:
    src = src.replace(old_top_n, '''            "error": res.get("error"),
            "n_frames": res["n_frames"],'''.replace("\n", nl), 1)
    print("OK: top-level metric_health kaldirildi")
else:
    print(f"SKIP: top-level anchor {src.count(old_top_n)} eslesme")

path.write_text(src, encoding="utf-8")
print("BITTI - main.py guncellendi")
