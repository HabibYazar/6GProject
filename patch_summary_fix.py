from pathlib import Path

path = Path("nsg_ai/main.py")
src = path.read_text(encoding="utf-8")
nl = "\r\n" if "\r\n" in src[:2000] else "\n"

# Hedef: eski kosullu merge blogu (yorumlar dahil, tam eslesme)
old = '''        # KPM health: runs has no metric_health column, so it lives inside
        # the summary jsonb where the UI and the campaign scorer can read it.
        if res.get("metric_health"):
            summary = {**(summary or {}),
                       "metric_health": res["metric_health"]}'''
old_n = old.replace("\n", nl)

cnt = src.count(old_n)
print(f"Eski kosullu blok eslesme: {cnt}")

if cnt == 1:
    new = '''        # KPM health: runs has no metric_health column, so it lives in the
        # summary jsonb. Always present — `null` means "checked, clean"; a
        # dict means "these samples were dropped, with caveats".
        summary = {**(summary or {}),
                   "metric_health": res.get("metric_health")}'''
    src = src.replace(old_n, new.replace("\n", nl), 1)
    print("OK: kosullu merge -> kosulsuz merge")
elif cnt == 0:
    # Belki yorumlar farkli — sadece if blogunu dene
    old_short = '''        if res.get("metric_health"):
            summary = {**(summary or {}),
                       "metric_health": res["metric_health"]}'''
    old_short_n = old_short.replace("\n", nl)
    cnt2 = src.count(old_short_n)
    print(f"Kisa blok eslesme: {cnt2}")
    if cnt2 == 1:
        new_short = '''        summary = {**(summary or {}),
                   "metric_health": res.get("metric_health")}'''
        src = src.replace(old_short_n, new_short.replace("\n", nl), 1)
        print("OK: kisa kosullu blok -> kosulsuz")
    else:
        idx = src.find("if res.get(\"metric_health\")")
        if idx >= 0:
            print("Debug:", repr(src[idx-80:idx+250]))
        print("FAIL: hedef bulunamadi")
        raise SystemExit(1)

path.write_text(src, encoding="utf-8")
print("BITTI")
